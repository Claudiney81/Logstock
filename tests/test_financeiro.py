import io
import os
import re
import sys
import tempfile
import unittest
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch
from openpyxl import Workbook, load_workbook
from sqlalchemy.exc import IntegrityError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import create_app
from app.extensions import db
from app.financeiro_importacao import ler_lancamentos_cliente
from app.models import Usuario
from app.financeiro_models import CadastroFinanceiro, ClienteFinanceiro, ContratoFinanceiro, ParcelaFinanceira, RecebimentoFinanceiro, EventoFinanceiro
from app.financeiro_service import (
    dinheiro, gerar_parcelas, previsao_comodato_reajustado, resumo,
    resumo_contrato, situacao, vencimento_mensal,
)
from app.utils.datas import hoje_local


class FinanceiroTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        with patch.dict(os.environ, {'LOGISTOCK_ADMIN_EMAIL': '', 'LOGISTOCK_ADMIN_PASSWORD': ''}):
            self.app = create_app({'TESTING': True, 'SECRET_KEY': 'financeiro-tests',
                'SQLALCHEMY_DATABASE_URI': 'sqlite:///' + str(Path(self.temp.name, 'test.db')).replace('\\','/'),
                'FINANCEIRO_HABILITADO': True, 'MAIL_SUPPRESS_SEND': True})
        self.ctx = self.app.app_context(); self.ctx.push()
        for i,perfil in enumerate(['admin','financeiro','estoque','gerente'],1):
            db.session.add(Usuario(id=i,nome=perfil,email=perfil+'@teste.local',senha_hash='unused',perfil=perfil))
        db.session.commit()
        self.client = self.app.test_client()
        self.login(1)

    def tearDown(self):
        db.session.remove();db.engine.dispose();self.ctx.pop();self.temp.cleanup()

    def login(self, uid):
        from flask import g
        g.pop('_login_user', None)
        with self.client.session_transaction() as s:
            s.clear();s['_user_id']=str(uid);s['_fresh']=True;s['financeiro_csrf']='test-token'

    def post(self,path,**data):
        return self.client.post(path,data={'csrf_token':'test-token',**data})

    def test_novo_lancamento_inicia_vazio(self):
        self.login(1)
        for modelo in ('venda', 'venda_avulsa', 'manutencao', 'comodato_fixo', 'comodato_variavel'):
            with self.subTest(modelo=modelo):
                resposta = self.client.get('/financeiro/contratos/novo?modalidade=' + modelo)
                self.assertEqual(resposta.status_code, 200)
                form = resposta.text.split('id="novo-lancamento"', 1)[1].split('</form>', 1)[0]
                self.assertIn('data-draft-off', form.split('>', 1)[0])
                self.assertIn('autocomplete="off"', form.split('>', 1)[0])
                self.assertNotIn('placeholder=', form)
                self.assertNotIn(' selected', form)
                for campo in re.findall(r'<input[^>]*>', form):
                    if 'type="hidden"' not in campo:
                        self.assertNotRegex(campo, r'value="[^"]+"')

    def test_tipos_de_negocio_preservam_historico(self):
        from app.financeiro_models import NomeModeloFinanceiro
        self.login(1)
        url = '/financeiro/cadastros/modelos-negocio'
        self.assertIn('Modelos de negócio', self.client.get('/financeiro/clientes').text)
        self.assertEqual(self.post(url, codigo='venda', nome='Outro').status_code, 400)
        self.assertEqual(self.post(url, acao='excluir', codigo='venda').status_code, 400)
        self.post(url, acao='cadastrar', nome='Instalação')
        self.post(url, acao='cadastrar', nome=' instalação ')
        codigo = NomeModeloFinanceiro.query.one().codigo
        self.assertIn('Instalação', self.client.get('/financeiro/contratos/novo').text)
        self.post(url, acao='excluir', codigo=codigo)
        self.assertEqual(NomeModeloFinanceiro.query.count(), 0)
        self.post(url, acao='cadastrar', nome='Projetos')
        codigo = NomeModeloFinanceiro.query.one().codigo
        self.contrato(codigo)
        self.post(url, acao='excluir', codigo=codigo)
        self.assertEqual(NomeModeloFinanceiro.query.one().nome, 'Projetos')
        tela = self.client.get(url).text
        self.assertNotIn('Em uso nos contratos', tela)
        self.assertIn('Modelos de negócio cadastrados', tela)
        self.assertIn('Cadastrar modelo', tela)
        self.assertNotIn('Padrão do sistema', tela)
        self.assertNotIn('Novos tipos usam', tela)
        self.assertNotIn('Ex. Instalação elétrica', tela)
        self.assertNotIn('name="acao" value="excluir"', tela)
        self.assertEqual(self.client.get('/financeiro/lancamentos?modalidade='+codigo).status_code, 200)

    def previa_importacao(self, *, numero=2, situacao_quitado='Quitado', total_venda=100):
        modelo = self.client.get('/financeiro/lancamentos/importar/modelo')
        self.assertEqual(modelo.status_code, 200)
        livro = load_workbook(io.BytesIO(modelo.data))
        livro['Clientes'].append(['Cliente importado', '01234567890'])
        livro['Contratos'].append(['VENDA-01', 'Cliente importado', 'Venda de sistema',
                                   situacao_quitado, 0, total_venda])
        livro['Contratos'].append(['COMODATO-01', 'Cliente importado', 'Comodato variável',
                                   'Em andamento', 120])
        livro['Parcelas'].append(['VENDA-01', 1, date(2024, 1, 15), 100, 100, date(2024, 1, 31), 95])
        livro['Parcelas'].append(['COMODATO-01', 1, date(2024, 2, 29), 84, 70])
        livro['Parcelas'].append(['COMODATO-01', numero, date(2024, 3, 31), 84])
        arquivo = io.BytesIO()
        livro.save(arquivo)
        arquivo.seek(0)
        return self.post('/financeiro/lancamentos/importar', planilha=(arquivo, 'lote.xlsx'))

    def test_importacao_valida_ou_calcula_total_das_parcelas(self):
        resposta = self.previa_importacao(total_venda=101)
        self.assertIn('O valor total do contrato deve ser igual à soma das parcelas.',
                      resposta.get_data(as_text=True))
        self.assertEqual(ContratoFinanceiro.query.count(), 0)
        previa = self.previa_importacao(total_venda=None).get_data(as_text=True)
        token = re.search(r'name="previa" value="([^"]+)"', previa)[1]
        self.assertEqual(self.post('/financeiro/lancamentos/importar', previa=token).status_code, 302)
        self.assertEqual(ContratoFinanceiro.query.filter_by(codigo='VENDA-01').one().valor_total,
                         Decimal('100.00'))

    def test_importacao_em_lote_preserva_historico_e_impede_reenvio(self):
        previa = self.previa_importacao().get_data(as_text=True)
        for valor in ('268,00', '95,00', '70,00'):
            self.assertIn(valor, previa)
        token = re.search(r'name="previa" value="([^"]+)"', previa)[1]
        self.assertEqual(ContratoFinanceiro.query.count(), 0)
        resposta = self.post('/financeiro/lancamentos/importar', previa=token)
        self.assertEqual(resposta.status_code, 302)
        venda = ContratoFinanceiro.query.filter_by(codigo='VENDA-01').one()
        self.assertEqual(len(venda.parcelas), 1)
        self.assertEqual(venda.parcelas[0].vencimento, date(2024, 1, 15))
        self.assertEqual(venda.parcelas[0].recebimentos[0].data_pagamento, date(2024, 1, 31))
        self.assertEqual(resumo(venda.parcelas)['aberto'], 0)
        comodato = ContratoFinanceiro.query.filter_by(codigo='COMODATO-01').one()
        self.assertEqual(comodato.parcelas[0].valor_real, Decimal('70'))
        self.assertIsNone(comodato.parcelas[1].valor_real)
        self.assertEqual(venda.cadastro_cliente.documento, '01234567890')
        repetida = self.post('/financeiro/lancamentos/importar', previa=token).get_data(as_text=True)
        self.assertIn('Código de contrato já existente', repetida)
        self.assertNotIn('Confirmar importação', repetida)
        self.assertEqual(ContratoFinanceiro.query.count(), 2)

    def test_importacao_em_lote_bloqueia_inconsistencias_e_outros_perfis(self):
        previa = self.previa_importacao(numero=1, situacao_quitado='Em andamento').get_data(as_text=True)
        self.assertIn('Número de parcela inválido ou repetido', previa)
        self.assertIn('A situação do contrato não corresponde aos pagamentos', previa)
        self.assertNotIn('Confirmar importação', previa)
        self.assertEqual(ContratoFinanceiro.query.count(), 0)
        for usuario in (2, 3, 4):
            self.login(usuario)
            self.assertEqual(self.client.get('/financeiro/lancamentos/importar').status_code, 403)
            self.assertEqual(self.client.get('/financeiro/lancamentos/importar/modelo').status_code, 403)
            self.assertEqual(self.post('/financeiro/lancamentos/importar').status_code, 403)
            self.assertNotIn('Importar dados', self.client.get('/financeiro/lancamentos').get_data(as_text=True))

    def test_importacao_em_lote_faz_rollback_em_falha_de_gravacao(self):
        previa = self.previa_importacao().get_data(as_text=True)
        token = re.search(r'name="previa" value="([^"]+)"', previa)[1]
        def falhar_apos_flush():
            db.session.flush()
            raise IntegrityError('teste', {}, ValueError())

        with patch.object(db.session, 'commit', side_effect=falhar_apos_flush):
            resposta = self.post('/financeiro/lancamentos/importar', previa=token)
        self.assertEqual(resposta.status_code, 409)
        for classe in (ClienteFinanceiro, ContratoFinanceiro, ParcelaFinanceira, RecebimentoFinanceiro):
            self.assertEqual(classe.query.count(), 0)

    def test_importacao_em_lote_reusa_cliente_e_detecta_contrato_com_outro_codigo(self):
        cliente = ClienteFinanceiro(nome='Cliente importado', documento='01234567890',
                                    telefone='1234', criado_por=1)
        db.session.add(cliente)
        db.session.commit()
        previa = self.previa_importacao().get_data(as_text=True)
        token = re.search(r'name="previa" value="([^"]+)"', previa)[1]
        self.assertEqual(self.post('/financeiro/lancamentos/importar', previa=token).status_code, 302)
        self.assertEqual(ClienteFinanceiro.query.one().telefone, '1234')
        venda = ContratoFinanceiro.query.filter_by(codigo='VENDA-01').one()
        venda.codigo = 'CODIGO-ANTERIOR'
        db.session.commit()
        previa = self.previa_importacao().get_data(as_text=True)
        self.assertIn('Possível duplicidade de contrato', previa)
        self.assertNotIn('Confirmar importação', previa)

    def test_importacao_individual_mantem_comodato_variavel_e_usa_coluna_p(self):
        livro = Workbook()
        aba = livro.active
        aba.title = 'Comodatos'
        aba.append([None] * 4 + ['Cliente'])
        for i in range(39):
            base = 2737 if i < 37 else 1955
            previsto = 1915.90 if i < 37 else 1368.50
            if i == 4:
                base, previsto = 1707, 1109.29
            vencimento = vencimento_mensal(date(2021, 4, 10), i)
            pagamento = vencimento if i < 3 else None
            recebido = (100, 120, None)[i] if i < 3 else None
            obs = 'Valor pago 95,00' if i == 1 else None
            aba.append([None] * 4 + ['Cliente', base, 'Comodato Variavel', 'Bel Energy', None,
                       previsto, 110 if i < 3 else None, vencimento, None, pagamento, None,
                       recebido, None, obs])
        planilha = io.BytesIO()
        livro.save(planilha)
        grupos, pendencias = ler_lancamentos_cliente(planilha, 'Cliente', 'comodatos')
        self.assertEqual(pendencias, [])
        self.assertEqual(len(grupos), 1)
        self.assertEqual(grupos[0]['dados']['base'], '2737.00')
        linhas = grupos[0]['parcelas']
        self.assertEqual(len(linhas), 39)
        self.assertEqual(linhas[0]['recebido'], '100.00')
        self.assertFalse(linhas[0]['conferir_recebido'])
        self.assertEqual(linhas[1]['recebido'], '95.00')
        self.assertEqual(linhas[1]['valor_auxiliar'], '120.00')
        self.assertFalse(linhas[1]['conferir_recebido'])
        self.assertIsNone(linhas[2]['data_pagamento'])
        self.assertIsNone(linhas[2]['recebido'])
        self.assertEqual(linhas[2]['observacao'], '')
        self.assertEqual(linhas[2]['data_pg_origem'], '10/06/2021')
        self.assertEqual(linhas[4]['previsao'], '1109.29')
        self.assertEqual(linhas[4]['observacao'], '')
        self.assertEqual(linhas[5]['observacao'], '')
        self.assertEqual(linhas[37]['previsao'], '1368.50')
        self.assertEqual(linhas[37]['observacao'], '')

    def test_importacao_unificada_com_duas_abas_e_reenvio(self):
        cliente = ClienteFinanceiro(nome='Teste conjunto', criado_por=1)
        db.session.add(cliente)
        db.session.commit()
        rota = f'/financeiro/clientes/{cliente.id}/importar-lancamentos'
        self.assertNotIn('name="tipo"', self.client.get(rota).get_data(as_text=True))
        livro = Workbook()
        venda = livro.active
        venda.title = 'Venda e Manutenção'
        venda.append([None]*4 + ['Cliente'])
        venda.append([None]*4 + [cliente.nome,'Venda','Solar','123','Pix',500,date(2025,1,1)])
        venda.append([None]*4 + ['Outro','Venda','Solar','555','Pix',200,date(2025,1,1)])
        def conferir():
            arquivo = io.BytesIO()
            livro.save(arquivo)
            arquivo.seek(0)
            html = self.post(rota, planilha=(arquivo,'exemplo.xlsx')).get_data(as_text=True)
            return html, re.search(r'name="previa" value="([^"]+)"', html)[1]
        _, so_venda = conferir()
        comodato = livro.create_sheet('Comodatos')
        comodato.append([None]*4 + ['Cliente'])
        comodato.append([None]*4 + [cliente.nome,700,'Comodato Fixo',None,None,700,700,date(2025,2,1)])
        html, completa = conferir()
        self.assertIn('2 parcelas em 2 contratos', html)
        self.assertEqual(ContratoFinanceiro.query.count(), 0)
        self.assertEqual(self.post(rota, previa=so_venda).status_code, 302)
        self.assertEqual(self.post(rota, previa=completa).status_code, 409)
        html, restante = conferir()
        self.assertIn('1 parcela em 1 contrato', html)
        self.assertEqual(self.post(rota, previa=restante).status_code, 302)
        self.assertEqual(self.post(rota, previa=restante).status_code, 409)
        self.assertEqual(ContratoFinanceiro.query.count(), 2)

    def test_importacao_individual_solicita_base_mensal_ausente(self):
        cliente = ClienteFinanceiro(nome='Romilson', criado_por=1)
        db.session.add(cliente)
        db.session.commit()
        livro = Workbook()
        aba = livro.active
        aba.title = 'Comodatos'
        aba.append([None] * 4 + ['Cliente'])
        aba.append([None] * 4 + ['Romilson', None, 'Comodato Variavel', None, None, 775,
                   None, date(2024, 1, 21), None, None, None, None, None, None])
        arquivo = io.BytesIO()
        livro.save(arquivo)
        arquivo.seek(0)
        rota = f'/financeiro/clientes/{cliente.id}/importar-lancamentos'
        previa = self.post(rota, tipo='comodatos', planilha=(arquivo, 'origem.xlsx'))
        html = previa.get_data(as_text=True)
        self.assertIn('Base mensal do contrato', html)
        token = re.search(r'name="previa" value="([^"]+)"', html)[1]
        self.assertEqual(self.post(rota, tipo='comodatos', previa=token).status_code, 400)
        self.assertEqual(ContratoFinanceiro.query.count(), 0)
        self.assertEqual(self.post(rota, tipo='comodatos', previa=token, base_1='775,00').status_code, 302)
        contrato = ContratoFinanceiro.query.one()
        self.assertEqual(contrato.base_mensal, Decimal('775.00'))
        self.assertEqual(contrato.parcelas[0].previsao, Decimal('775.00'))
        self.assertIsNone(contrato.parcelas[0].valor_real)

    def test_importacao_individual_aproveita_previsao_constante_do_comodato_fixo(self):
        livro = Workbook()
        aba = livro.active
        aba.title = 'Comodatos'
        aba.append([None] * 4 + ['Cliente'])
        for mes in (1, 2):
            aba.append([None] * 4 + ['Romilson', None, 'Comodato Fixo', None, None, 775,
                       None, date(2024, mes, 21)])
        arquivo = io.BytesIO()
        livro.save(arquivo)
        grupos, pendencias = ler_lancamentos_cliente(arquivo, 'Romilson', 'comodatos')
        self.assertEqual(pendencias, [])
        self.assertEqual(len(grupos), 1)
        self.assertEqual(grupos[0]['dados']['base'], '775.00')
        self.assertEqual(grupos[0]['dados']['fornecedor'], '')
        self.assertTrue(grupos[0]['base_da_previsao'])

    def test_quadros_financeiros_separam_modelos_e_preservam_filtros(self):
        grupos = {
            'comodato_fixo': ('comodato_fixo',),
            'comodato_variavel': ('comodato_variavel',),
            'vendas': ('venda', 'venda_avulsa'),
            'manutencao': ('manutencao', 'manutencao_sfv', 'manutencao_joao', 'adequacao'),
        }
        codigos = {}
        for i, modelo in enumerate((m for modelos in grupos.values() for m in modelos), 1):
            codigos[modelo] = f'QUADRO-{i:02d}'
            contrato = self.contrato(modelo, codigo=codigos[modelo])
            if modelo == 'venda':
                contrato.parcelas[0].recebimentos.append(RecebimentoFinanceiro(
                    valor=Decimal('123.45'), data_pagamento=date(2024, 2, 1), criado_por=1,
                ))
                db.session.commit()

        painel = '/financeiro/relatorios/painel'
        detalhe = '/financeiro/relatorios'
        filtros = {'busca': 'Bucar', 'inicio': '2024-02-01', 'fim': '2024-02-29'}
        for quadro, modelos in [*grupos.items(), ('venda_avulsa', ('venda_avulsa',))]:
            with self.subTest(quadro=quadro):
                args = {'quadro': quadro, **filtros}
                html = self.client.get(painel, query_string=args).get_data(as_text=True)
                detalhes = self.client.get(detalhe, query_string={**args, 'visao': 'detalhado'}).get_data(as_text=True)
                csv = self.client.get(detalhe + '/exportar', query_string={**args, 'formato': 'csv'}).get_data(as_text=True)
                for modelo, codigo in codigos.items():
                    presente = modelo in modelos and modelo != 'comodato_variavel'
                    self.assertEqual(codigo in html, modelo in modelos)
                    self.assertEqual(codigo in detalhes, modelo in modelos)
                    self.assertEqual(codigo in csv, presente)
                for tela in (html, detalhes):
                    self.assertEqual(tela.count('Mês atual e próximos três meses'), 1)
                    for rotulo in ('Valor total de contratos', 'Valor total recebido', 'Valor total a receber', 'Valor total em atraso'):
                        self.assertIn(rotulo, tela)
                    for removido in ('Aguardando medição', 'Total em atraso', 'Projeção de vencimentos', 'Valor previsto'):
                        self.assertNotIn(removido, tela)
                self.assertEqual('123,45' in html, quadro in ('completo', 'vendas'))
                self.assertIn('inicio=2024-02-01', html)
                self.assertIn('busca=Bucar', html)
        antigo = self.client.get(painel, query_string={'quadro': 'comodatos', **filtros})
        self.assertEqual(antigo.status_code, 200)
        self.assertIn(codigos['comodato_fixo'], antigo.get_data(as_text=True))
        self.assertIn(codigos['comodato_variavel'], antigo.get_data(as_text=True))
        args = {'quadro': 'completo', 'visao': 'detalhado', **filtros}
        lista = self.client.get(detalhe, query_string=args).get_data(as_text=True)
        self.assertIn('report-parcelas', lista)
        self.assertIn('Bucar Engenharia', lista)
        self.assertIn('window.print()', lista)
        analitico = self.client.get(detalhe, query_string={**args, 'imprimir': 1})
        for modelo, codigo in codigos.items():
            # Sem medição, o contrato variável só participa da projeção consolidada.
            self.assertEqual(codigo in analitico.get_data(as_text=True), modelo != 'comodato_variavel')

    def test_lista_de_clientes_do_relatorio_filtra_pagina_e_exportacao(self):
        cliente = ClienteFinanceiro(nome='ZZ Cadastrado', documento='12345678901', criado_por=1)
        db.session.add(cliente)
        for i in range(22):
            contrato = ContratoFinanceiro(
                codigo=f'LISTA-{i:02d}', cliente=f'Cliente legado {i:02d}',
                modalidade='venda', quantidade_parcelas=1, primeiro_vencimento=date(2024, 2, 10),
                base_mensal=Decimal('100'), criado_por=1,
            )
            if i == 21:
                contrato.cadastro_cliente = cliente
            gerar_parcelas(contrato)
            db.session.add(contrato)
        db.session.commit()
        rota = '/financeiro/relatorios'
        filtros = {'quadro': 'vendas', 'inicio': '2024-02-01', 'fim': '2024-02-29'}
        html = self.client.get(rota, query_string=filtros).get_data(as_text=True)
        self.assertNotIn('aria-label="Ver parcelas de ', html)
        self.assertNotIn('LISTA-00', html)
        pagina = self.client.get(rota, query_string={**filtros, 'busca': 'Cliente legado', 'pagina': 2}).get_data(as_text=True)
        self.assertEqual(pagina.count('aria-label="Ver parcelas de '), 2)
        self.assertIn('Página 2 de 2', pagina)
        self.assertIn('Ver parcelas de ZZ Cadastrado', pagina)
        busca = self.client.get(rota, query_string={**filtros, 'busca': '123.456.789-01'}).get_data(as_text=True)
        self.assertEqual(busca.count('aria-label="Ver parcelas de '), 1)
        self.assertIn(f'cliente_id={cliente.id}', busca)
        detalhe = self.client.get(rota, query_string={**filtros, 'pagina': 2,
            'cliente_legado': 'Cliente legado 20'}).get_data(as_text=True)
        self.assertIn('>Voltar</a>', detalhe)
        self.assertIn('pagina=2', detalhe)
        self.assertIn('LISTA-20', detalhe)
        self.assertNotIn('LISTA-21', detalhe)
        self.assertIn('Baixar CSV (cliente selecionado)', detalhe)
        exportacao = self.client.get(rota + '/exportar', query_string={**filtros, 'formato': 'csv',
            'cliente_legado': 'Cliente legado 20'}).get_data(as_text=True)
        self.assertIn('LISTA-20', exportacao)
        self.assertNotIn('LISTA-21', exportacao)
        completa = self.client.get(rota + '/exportar', query_string={**filtros, 'formato': 'csv',
            'pagina': 2}).get_data(as_text=True)
        self.assertIn('LISTA-00', completa)
        self.assertIn('LISTA-21', completa)

    def test_relatorio_geral_exporta_a_visao_selecionada(self):
        venda = self.contrato('venda', codigo='ANALITICO-01')
        outro = self.contrato('manutencao', codigo='ANALITICO-02')
        outro.cliente = 'Outro Cliente'
        for modalidade in ('venda_avulsa', 'comodato_fixo', 'comodato_variavel'):
            self.contrato(modalidade, codigo=f'GERAL-{modalidade}')
        venda.parcelas[0].recebimentos.append(RecebimentoFinanceiro(
            valor=Decimal('123.45'), data_pagamento=date(2024, 2, 1), criado_por=1,
        ))
        db.session.commit()
        rota = '/financeiro/relatorios'
        filtros = {'quadro': 'completo', 'busca': 'Bucar', 'inicio': '2024-02-01', 'fim': '2024-02-29'}
        painel = self.client.get(rota + '/painel', query_string=filtros, follow_redirects=True).get_data(as_text=True)
        self.assertIn('<h1>Relatório geral</h1>', painel)
        self.assertIn('<select class="form-select" id="visao" name="visao">', painel)
        self.assertIn('value="detalhado"', painel)
        self.assertIn('value="resumo"', painel)
        geral = self.client.get(rota, query_string=filtros).get_data(as_text=True)
        self.assertIn('<h1>Relatório geral</h1>', geral)
        self.assertEqual(geral.count('id="visao"'), 1)
        self.assertIn('id="busca"', geral)
        self.assertNotIn('Período e opções do relatório', geral)
        self.assertIn('Mês atual e próximos três meses', geral)
        self.assertIn('value="resumo" selected', geral)
        self.assertIn('Totais por modelo', geral)
        self.assertIn('href="/financeiro/relatorios?quadro=completo&amp;visao=resumo&amp;inicio=2024-02-01', geral)
        self.assertNotIn('Voltar ao relatório geral', geral)
        self.assertNotIn('todos do recorte', geral)
        self.assertIn('form="filtros-relatorio-geral" formaction="/financeiro/relatorios/exportar"', geral)
        self.assertIn('>Excel</button>', geral)
        self.assertIn('>CSV</button>', geral)
        for quadro in ('vendas', 'venda_sistema', 'venda_avulsa', 'manutencao', 'comodato_fixo', 'comodato_variavel'):
            html = self.client.get(rota + '/painel', query_string={**filtros, 'quadro': quadro}).get_data(as_text=True)
            self.assertIn('id="visao"', html)
            self.assertIn('quadro=completo', html)
            detalhe = self.client.get(rota, query_string={**filtros, 'quadro': quadro, 'visao': 'resumo'})
            self.assertIn('Totais por cliente', detalhe.get_data(as_text=True))
        consolidado = self.client.get(rota + '/exportar', query_string={
            **filtros, 'busca': '', 'formato': 'csv',
        }).get_data(as_text=True).splitlines()
        self.assertEqual(len(consolidado), 7)
        for nome in ('Venda de sistema', 'Venda de material', 'Manutenção', 'Comodato fixo', 'Comodato variável'):
            self.assertTrue(any(linha.startswith(f'{nome};') for linha in consolidado), nome)
        filtrado = self.client.get(rota + '/exportar', query_string={
            **filtros, 'formato': 'xlsx', 'abas': '1', 'visao': 'detalhado',
        })
        with io.BytesIO(filtrado.data) as arquivo:
            livro_filtrado = load_workbook(arquivo, read_only=True)
            try:
                self.assertEqual({linha[1] for linha in list(livro_filtrado['Analítico'].values)[1:]},
                                 {'Bucar Engenharia'})
                self.assertNotIn('Manutenção', {linha[0] for linha in livro_filtrado['Sintético'].values})
            finally:
                livro_filtrado.close()

        args = {'quadro': 'vendas', 'visao': 'resumo', 'tipo': 'recebimentos',
                'inicio': '2024-02-01', 'fim': '2024-02-29'}
        resumo_html = self.client.get(rota, query_string=args).get_data(as_text=True)
        self.assertIn('Totais por cliente', resumo_html)
        self.assertIn('R$ 123,45', resumo_html)
        self.assertIn('value="resumo" selected', resumo_html)
        self.assertIn('tipo=recebimentos', resumo_html)
        csv = self.client.get(rota + '/exportar', query_string={**args, 'formato': 'csv'}).get_data(as_text=True)
        self.assertEqual(csv.lstrip('\ufeff').splitlines(), [
            'Cliente;Valor total de contratos;Valor total recebido;Valor total a receber;Valor total em atraso',
            'Bucar Engenharia;172800,00;123,45;3600,00;3600,00',
        ])
        resposta = self.client.get(rota + '/exportar', query_string={**args, 'formato': 'xlsx'})
        livro = load_workbook(io.BytesIO(resposta.data), read_only=True)
        try:
            self.assertEqual(list(livro.active.values), [
                ('Cliente', 'Valor total de contratos', 'Valor total recebido', 'Valor total a receber', 'Valor total em atraso'),
                ('Bucar Engenharia', 172800, 123.45, 3600, 3600),
            ])
        finally:
            livro.close()
        analitico = self.client.get(rota + '/exportar', query_string={
            **args, 'visao': 'detalhado', 'formato': 'csv',
        }).get_data(as_text=True)
        self.assertIn('Contrato;Cliente;Modelo de negócio;Parcela;', analitico)
        self.assertIn('ANALITICO-01', analitico)
        self.assertNotIn('ANALITICO-02', analitico)
        for selecao in (filtros, args):
            with self.subTest(quadro=selecao['quadro']):
                parametros = {**selecao, 'formato': 'xlsx'}
                resposta = self.client.get(rota + '/exportar', query_string={**parametros, 'abas': '1'})
                self.assertEqual(resposta.status_code, 200)
                combinado = load_workbook(io.BytesIO(resposta.data), read_only=True)
                try:
                    esperado = ['Sintético', 'Analítico']
                    self.assertEqual(combinado.sheetnames, esperado)
                    for aba, visao in [('Sintético', 'resumo'), ('Analítico', 'detalhado')]:
                        separada = self.client.get(rota + '/exportar', query_string={**parametros, 'visao': visao})
                        original = load_workbook(io.BytesIO(separada.data), read_only=True)
                        try:
                            self.assertEqual(list(combinado[aba].values), list(original.active.values))
                        finally:
                            original.close()
                finally:
                    combinado.close()

    def test_total_variavel_60_parcelas(self):
        from app.routes.financeiro import valor_contrato_relatorio
        c = ContratoFinanceiro(codigo='VAR60', cliente='Teste', modalidade='comodato_variavel',
            quantidade_parcelas=60, primeiro_vencimento=date(2024, 1, 1),
            base_mensal=Decimal('1000'), criado_por=1)
        gerar_parcelas(c)
        for p in c.parcelas:
            p.previsao = Decimal('700' if p.numero <= 36 else '930')
        db.session.add(c)
        db.session.commit()
        for medicao, total in [(None, 47520), (750, 50691.33), (825, 52819.44)]:
            if medicao:
                medida = next(p for p in c.parcelas if p.valor_real is None)
                medida.valor_real = Decimal(medicao)
                medida.recebimentos.append(RecebimentoFinanceiro(
                    valor=medida.valor_real, data_pagamento=medida.vencimento, criado_por=1))
                db.session.commit()
            self.assertEqual(valor_contrato_relatorio(c), Decimal(str(total)))
            lista = self.client.get(f'/financeiro/lancamentos?contrato_id={c.id}&inicio=2024-01-01&fim=2024-01-31').get_data(as_text=True)
            self.assertIn('Previsão inicial', lista)
            self.assertIn('Projeção atualizada', lista)
            self.assertIn('R$ ' + format(total, ',.2f').translate(str.maketrans(',.', '.,')), lista)
            html = self.client.get('/financeiro/relatorios', query_string=dict(
                quadro='comodato_variavel', inicio='2024-01-01', fim='2024-12-31')).get_data(as_text=True)
            self.assertIn('R$ ' + format(total, ',.2f').translate(str.maketrans(',.', '.,')),
                          html.split('data-fin-metric="contratado">')[1].split('</strong>')[0])
        for p in c.parcelas[2:]:
            p.valor_real = Decimal('700')
        self.assertEqual(valor_contrato_relatorio(c), 42175)

    def test_resumo_adonias_geral_e_variavel(self):
        from financeiro_demo import montar_exemplo_adonias
        ident = montar_exemplo_adonias(db, db.session.get(Usuario, 1), leituras=[900] * 12)
        db.session.commit()
        cliente = db.session.get(ContratoFinanceiro, ident).cliente_id
        rota = '/financeiro/relatorios'
        for visao in ('detalhado', 'resumo'):
            filtros = dict(quadro='comodato_variavel', visao=visao)
            html = self.client.get(rota, query_string=filtros).get_data(as_text=True)
            self.assertIn('class="fin-panel d-none d-print-block" id="analise-impressa"', html)
            self.assertNotIn('Baixar análise em Excel', html)
            impressao = html.split('id="analise-impressa"', 1)[1].split('id="projecoes"', 1)[0]
            self.assertIn('Memória de cálculo', impressao)
            self.assertNotIn('<details', impressao)
            self.assertIn('Projeção atualizada', html)
            self.assertIn('62.705,95', html)
            self.assertIn('7.667,33', html)
            resposta = self.client.get(rota + '/exportar', query_string=dict(filtros, formato='xlsx', abas=1))
            livro = load_workbook(io.BytesIO(resposta.data))
            self.assertEqual(livro.sheetnames, ['Sintético', 'Analítico', 'Análise percentual'])
            self.assertEqual(livro['Análise percentual']['H2'].value, 0.1)
            self.assertEqual(livro['Análise percentual']['B137'].value, 132)
            self.assertNotIn('Saldo futuro ajustado', [r[0] for r in livro['Sintético'].values])
            livro.close()
            for filtro in (dict(contrato_id=ident), dict(busca='Solar Horizonte')):
                html = self.client.get(rota, query_string=dict(filtros, **filtro)).get_data(as_text=True)
                self.assertIn('Acumulado do contrato', html)
        for quadro in ('completo', 'comodato_variavel'):
            filtros = dict(quadro=quadro, cliente_id=cliente, visao='resumo',
                           inicio='2026-01-01', fim='2026-12-31')
            html = self.client.get(rota, query_string=dict(filtros, imprimir=1)).get_data(as_text=True)
            resposta = self.client.get(rota + '/exportar', query_string=dict(filtros, formato='xlsx', abas=1))
            livro = load_workbook(io.BytesIO(resposta.data))
            dados = {r[0]: r[1] for r in livro['Sintético'].values}
            if quadro == 'completo':
                self.assertNotIn('Acumulado do contrato', html)
                self.assertNotIn('Ver estimativas por contrato', html)
                self.assertNotIn('Índice de variação', dados)
                self.assertNotIn('Saldo futuro ajustado', dados)
                self.assertIn('6.300,00', html)
                livro.close()
                continue
            resumo = html.split('Acumulado do contrato</h2>')[1].split('id="projecoes"')[0]
            for valor in ('8.400,00', '7.560,00', '6.300,00', '-10,00%', '61.445,95'):
                self.assertIn(valor, resumo)
            self.assertNotIn('Índice de variação', dados)
            self.assertEqual(livro.sheetnames, ['Sintético', 'Analítico', 'Análise percentual'])
            analise = livro['Análise percentual']
            self.assertEqual(analise['O1'].value, 'Variação da receita prevista (R$)')
            self.assertEqual(analise['G2'].value, 0.9)
            self.assertEqual(analise['G2'].number_format, '0.00%')
            self.assertEqual(analise['B137'].value, 132)
            livro.close()
            resposta = self.client.get(rota + '/exportar', query_string=dict(filtros, formato='xlsx', analise=1))
            livro = load_workbook(io.BytesIO(resposta.data))
            titulos, valores = livro['Acumulado'].values
            dados = dict(zip(titulos, valores))
            self.assertEqual(livro['Parcelas'].max_row, 133)
            self.assertEqual(livro['Parcelas']['H2'].number_format, '0.00%')
            self.assertEqual(dados['Índice de redução (+) ou aumento (−)'], 0.1)
            self.assertEqual(dados['Realizado sobre o previsto'], 0.9)
            self.assertEqual(dados['Índice de variação'], -0.1)
            self.assertEqual(dados['Saldo futuro ajustado'], 61445.95)
            livro.close()

    def test_ajuste_variavel_exclui_juros_descontos_e_baixas(self):
        from app.financeiro_service import projecao_variavel
        c = self.contrato()
        p = c.parcelas[0]
        p.previsao = Decimal('1000')
        p.valor_real = Decimal('1240')
        p.juros = Decimal('50')
        p.desconto_concedido = Decimal('10')
        e = projecao_variavel(c)
        self.assertEqual(e['realizado'], 1200)
        self.assertEqual(e['pendente'], 1240)
        self.assertEqual(e['desempenho'], 120)
        self.assertEqual(e['indice'], Decimal('16.67'))
        self.assertEqual(e['mensal'], 1470)
        self.assertEqual(sum(e['por_numero'].values()), e['futuro'])

    def test_competencia_exclui_medicao_e_pagamento_posteriores(self):
        c = self.contrato()
        p, q = c.parcelas[:2]
        p.valor_real = Decimal('630')
        q.valor_real = Decimal('1890')
        p.recebimentos.append(RecebimentoFinanceiro(
            valor=p.valor_real, data_pagamento=date(2024,2,10), criado_por=1))
        db.session.commit()
        args = dict(quadro='comodato_variavel', competencia='2024-01', visao='detalhado',
                    contrato_id=c.id, formato='xlsx', abas=1)
        r = self.client.get('/financeiro/relatorios/exportar', query_string=args)
        livro = load_workbook(io.BytesIO(r.data))
        self.assertEqual(livro['Sintético']['D2'].value, 0)
        self.assertEqual(livro['Análise percentual']['D2'].value, 630)
        self.assertIsNone(livro['Análise percentual']['G7'].value)
        self.assertIsNone(livro['Analítico']['I2'].value)
        self.assertEqual(livro['Análise percentual']['M7'].value, 630)
        livro.close()
        self.assertEqual(q.valor_real, 1890)

    def test_evolucao_solar_horizonte_no_excel(self):
        from financeiro_demo import montar_exemplo_adonias
        ident = montar_exemplo_adonias(db, db.session.get(Usuario, 1))
        db.session.commit()
        r = self.client.get('/financeiro/relatorios/exportar', query_string=dict(
            contrato_id=ident, quadro='comodato_variavel', formato='xlsx', abas=1))
        livro = load_workbook(io.BytesIO(r.data))
        aba = livro['Análise percentual']
        self.assertEqual(aba['I5'].value, 'Variação acumulada (%)')
        self.assertEqual(aba['J5'].value, 'Saldo futuro projetado (R$)')
        self.assertAlmostEqual(aba['I6'].value, 35 / 735)
        self.assertEqual(aba['J6'].value, 79591.06)
        self.assertAlmostEqual(aba['I17'].value, -427 / 8400)
        self.assertEqual(aba['J17'].value, 64802.72)
        self.assertIsNone(aba['I18'].value)
        self.assertIsNone(aba['J18'].value)
        self.assertEqual(aba['J17'].value, aba['K2'].value)
        livro.close()

    def test_exemplo_adonias(self):
        from financeiro_demo import montar_exemplo_adonias
        from app.financeiro_service import projecao_variavel
        ident = montar_exemplo_adonias(db, db.session.get(Usuario, 1), leituras=[900] * 12)
        c = db.session.get(ContratoFinanceiro, ident)
        with patch('app.financeiro_service.hoje_local', return_value=date(2026, 12, 26)):
            e = projecao_variavel(c)
            self.assertEqual((e['previsto'], e['realizado'], e['recebido'], e['atraso'],
                              e['indice']), (8400, 7560, 6300, 1260, -10))
            self.assertEqual(e['original'], Decimal('68273.28'))
            self.assertEqual(e['futuro'], Decimal('61445.95'))
            self.assertEqual(sum(e['por_numero'].values()), e['futuro'])
            p = c.parcelas[5]
            p.recebimentos.append(RecebimentoFinanceiro(
                valor=p.valor_real, data_pagamento=p.vencimento, criado_por=1))
            atualizado = projecao_variavel(c)
            self.assertEqual(atualizado['futuro'], e['futuro'])
            self.assertEqual(atualizado['atraso'], 630)
            self.assertEqual(atualizado['recebido'], 6930)
            c.parcelas[12].valor_real = Decimal('707')
            self.assertEqual(projecao_variavel(c)['indice'], Decimal('-9.22'))

    def test_projecao_sem_medicao_respeita_previsoes_individuais(self):
        from app.financeiro_service import projecao_variavel
        c = self.contrato()
        c.parcelas[1].previsao = Decimal('710.00')
        db.session.commit()
        esperado = Decimal('1260') * 35 + Decimal('710') + Decimal('900') * 12
        self.assertEqual(projecao_variavel(c)['saldo'], esperado)
        rota = '/financeiro/relatorios'
        args = dict(quadro='comodato_variavel', competencia='2024-02', visao='resumo')
        with patch('app.routes.financeiro.hoje_local', return_value=date(2024, 2, 1)):
            html = self.client.get(rota, query_string=args).get_data(as_text=True)
            self.assertIn('55.610,00', html)
            mensal = self.client.get(rota + '/exportar', query_string=dict(
                args, formato='csv', projecao=1)).get_data(as_text=True)
            self.assertIn('02/2024;55610,00;0,00;0,00;0,00;;;;;;710,00', mensal)
        xlsx = self.client.get(rota + '/exportar', query_string=dict(args, formato='xlsx', abas=1))
        livro = load_workbook(io.BytesIO(xlsx.data))
        self.assertEqual(list(livro.active.values)[1][1:6], (55610, 55610, 0, 55610, 0))
        livro.close()

    def test_projecao_kwh_inclui_leituras_em_aberto(self):
        from app.financeiro_service import projecao_variavel
        c = self.contrato()
        c.tarifa_kwh = Decimal('1')
        c.previsao_geracao = Decimal('1800')
        for p, leitura in zip(c.parcelas, (2230, 2370, 2100)):
            p.geracao_kwh = Decimal(leitura)
            p.valor_real = previsao_comodato_reajustado(p.geracao_kwh, p.numero)
        for p in c.parcelas[:2]:
            p.recebimentos.append(RecebimentoFinanceiro(
                valor=p.valor_real, data_pagamento=p.vencimento, criado_por=1))
        e = projecao_variavel(c)
        self.assertEqual(e['kwh'], Decimal('2233.33'))
        self.assertEqual(e['mensal'], Decimal('1504.48'))
        self.assertEqual(e['por_numero'][37], Decimal('1074.63'))
        p = c.parcelas[2]
        p.recebimentos.append(RecebimentoFinanceiro(
            valor=p.valor_real, data_pagamento=p.vencimento, criado_por=1))
        self.assertEqual(projecao_variavel(c)['kwh'], Decimal('2233.33'))
        self.assertIsNone(c.parcelas[3].valor_real)

    def test_projecao_variavel_acumulada(self):
        from app.financeiro_service import projecao_variavel
        c = self.contrato()
        self.assertEqual(projecao_variavel(c)['mensal'], Decimal('1260'))
        for p, valor, esperado in zip(c.parcelas, ('700', '770', '693'), ('700', '735', '721')):
            p.valor_real = Decimal(valor)
            p.recebimentos.append(RecebimentoFinanceiro(
                valor=p.valor_real, data_pagamento=p.vencimento, criado_por=1))
            self.assertEqual(projecao_variavel(c)['mensal'], Decimal(esperado))
        db.session.commit()
        args = dict(quadro='comodato_variavel', competencia='2024-04', visao='resumo')
        rota = '/financeiro/relatorios'
        with patch('app.routes.financeiro.hoje_local', return_value=date(2024, 4, 1)):
            html = self.client.get(rota, query_string=args).get_data(as_text=True)
            self.assertIn('29.973,00', html)
            self.assertIn('29.973,00', html.split('Saldo estimado do comodato variável')[1])
            self.assertIn('Posição em 01/04/2024', html)
        xlsx = self.client.get(rota + '/exportar', query_string=dict(args, formato='xlsx', abas=1))
        livro = load_workbook(io.BytesIO(xlsx.data))
        self.assertEqual(list(livro.active.values)[1][1:6], (56160, 32136, 2163, 29973, 0))
        livro.close()
        self.assertIsNone(c.parcelas[3].valor_real)

    def test_projecao_competencia_separa_atrasos_antecipacoes_e_medicoes(self):
        c = self.contrato('venda', codigo='FIXO')
        v = self.contrato('comodato_variavel', codigo='VAR')
        v.cliente = 'Cliente variável'
        c.parcelas[11].vencimento = date(2024, 12, 1)
        c.parcelas[12].recebimentos.append(RecebimentoFinanceiro(
            valor=Decimal('1800'), data_pagamento=date(2024, 12, 10), criado_por=1))
        db.session.commit()
        rota = '/financeiro/relatorios'
        dados = dict(quadro='completo', competencia='2024-11')
        with patch('app.routes.financeiro.hoje_local', return_value=date(2024, 12, 16)):
            html = self.client.get(rota, query_string=dados).get_data(as_text=True)
            self.assertIn('Mês atual e próximos três meses', html)
            self.assertIn('Parcelas em aberto de 03/2025', html)
            self.assertNotIn('Parcelas em aberto de 04/2025', html)
            xlsx = self.client.get(rota + '/exportar', query_string=dict(dados, formato='xlsx', abas=1))
            livro = load_workbook(io.BytesIO(xlsx.data))
            self.assertEqual(livro.sheetnames, ['Sintético', 'Analítico'])
            livro.close()
            import csv as leitor_csv
            mensal = self.client.get(rota + '/exportar', query_string=dict(
                dados, projecao=1, formato='csv')).get_data(as_text=True)
            colunas, *linhas = leitor_csv.reader(io.StringIO(mensal), delimiter=';')
            self.assertNotIn('Aguardando medição (previsto)', colunas)
            meses = [r for r in linhas if r[2]]
            self.assertEqual([r[0] for r in meses], ['12/2024', '01/2025', '02/2025', '03/2025'])
            self.assertEqual([r[3] for r in meses], ['1800,00', '0,00', '1800,00', '1800,00'])
            self.assertEqual(meses[0][2], '1800,00')
            self.assertIn('A receber (projetado)', html)
            self.assertNotIn('Estimativa de comodato variável', html)
            self.assertEqual(colunas[-1], 'A receber (projetado)')
            self.assertEqual([r[-1] for r in meses], ['3060,00', '1260,00', '3060,00', '3060,00'])
            self.assertEqual([r[8] for r in linhas if len(r) > 7 and r[7] == 'FIXO'], ['12', '14', '15'])
            self.assertFalse(any('VAR' in r for r in linhas))
            csv = self.client.get(rota + '/exportar', query_string=dict(
                dados, projecao=1, busca='Bucar', formato='csv')).get_data(as_text=True)
            self.assertIn('28/02/2025;Bucar Engenharia;FIXO;14;1800,00', csv)
            self.assertNotIn('Cliente variável', csv)
            self.assertNotIn('Aguardando medição', csv)

    def test_relatorio_contrato_unico_com_vencidas_e_futuras(self):
        contrato = self.contrato('venda', codigo='UNICO')
        contrato.parcelas[0].recebimentos.append(RecebimentoFinanceiro(
            valor=Decimal('1800'), data_pagamento=date(2024, 1, 31), criado_por=1))
        db.session.commit()
        for quadro in ('completo', 'venda_sistema'):
            with self.subTest(quadro=quadro), patch('app.financeiro_service.hoje_local', return_value=date(2024, 3, 1)):
                resposta = self.client.get('/financeiro/relatorios/exportar', query_string=dict(
                    quadro=quadro, inicio='2024-01-01', fim='2024-03-31', formato='xlsx', abas=1))
                livro = load_workbook(io.BytesIO(resposta.data))
                self.assertEqual(livro.sheetnames, ['Sintético', 'Analítico'])
                self.assertEqual(livro['Analítico'].max_row, 4)
                self.assertEqual(list(livro['Sintético'].values)[1][1:], (86400, 1800, 3600, 1800))
                livro.close()

    def test_relatorio_competencia_e_colunas(self):
        venda = self.contrato('venda', codigo='FIXO')
        variavel = self.contrato('comodato_variavel', codigo='VAR')
        variavel.cliente = 'Segundo Cliente'
        db.session.commit()
        rota = '/financeiro/relatorios'
        dados = dict(quadro='completo', competencia='2024-02')
        html = self.client.get(rota, query_string=dados).get_data(as_text=True)
        self.assertIn('value="2024-02-29"', html)
        self.assertIn('Competência 02/2024', html)
        self.assertIn('Valor total de contratos', html)
        self.assertIn('Todos os clientes', html)
        self.assertEqual(self.client.get(rota, query_string=dict(dados, competencia='2024-13')).status_code, 400)
        resposta = self.client.get(rota + '/exportar', query_string=dict(dados, formato='xlsx', abas=1))
        livro = load_workbook(io.BytesIO(resposta.data))
        aba = livro['Analítico']
        self.assertFalse(aba.column_dimensions['A'].hidden)
        self.assertIn('1', aba.print_title_rows)
        cabecalho, *linhas = list(aba.values)
        self.assertEqual(len(linhas), 1)
        for campo in ('Valor mensal de referência', 'Valor real'):
            self.assertNotIn(campo, cabecalho)
        por_codigo = {linha[0]:dict(zip(cabecalho, linha)) for linha in linhas}
        self.assertEqual(por_codigo['FIXO']['Valor total do contrato'], 86400)
        self.assertEqual(por_codigo['FIXO']['Valor da parcela'], 1800)
        self.assertNotIn('Valor previsto', cabecalho)
        self.assertNotIn('VAR', por_codigo)
        titulos, *resumo_geral = list(livro['Sintético'].values)
        self.assertEqual(titulos[1:5], ('Valor total de contratos', 'Valor total recebido',
                                        'Valor total a receber', 'Valor total em atraso'))
        self.assertEqual(resumo_geral[-1][0], 'Total geral')
        self.assertEqual(next(r for r in resumo_geral if r[0] == 'Total geral')[:5], ('Total geral', 142560, 0, 1800, 1800))
        livro.close()
        dados.update(busca=venda.cliente, visao='detalhado')
        csv = self.client.get(rota + '/exportar', query_string=dados).get_data(as_text=True)
        self.assertNotIn('Valor previsto', csv)
        self.assertNotIn('Segundo Cliente', csv)
        self.assertIn('29/02/2024;86400,00;1800,00', csv)

    def test_relatorio_geral_mantem_clientes_e_conta_pagamento_fora_do_vencimento(self):
        contrato = self.contrato('comodato_variavel', codigo='PAGAMENTO-ANTECIPADO')
        parcela = contrato.parcelas[0]
        parcela.valor_real = Decimal('1181.00')
        parcela.recebimentos.append(RecebimentoFinanceiro(
            valor=Decimal('1181.00'), data_pagamento=date(2023, 12, 20), criado_por=1,
        ))
        db.session.add(ClienteFinanceiro(nome='Cliente sem contrato', criado_por=1))
        db.session.commit()
        rota = '/financeiro/relatorios'
        filtros = {'quadro': 'completo', 'inicio': '2023-12-01', 'fim': '2023-12-31'}
        sintetico = self.client.get(rota, query_string=filtros).get_data(as_text=True)
        self.assertIn('R$ 1.181,00', sintetico)
        self.assertNotIn('Bucar Engenharia', sintetico)
        self.assertNotIn('Cliente sem contrato', sintetico.split('Imprimir / PDF')[-1])
        csv = self.client.get(rota + '/exportar', query_string={**filtros, 'formato': 'csv'}).get_data(as_text=True)
        self.assertIn('Total geral;52638,86;1181,00;0,00;0,00', csv)
        analitico = self.client.get(rota, query_string={**filtros, 'visao': 'detalhado'}).get_data(as_text=True)
        self.assertNotIn('Ver parcelas de Cliente sem contrato', analitico)
        filtrado = self.client.get(rota, query_string={**filtros, 'visao': 'detalhado', 'busca': 'Cliente sem contrato'}).get_data(as_text=True)
        self.assertIn('Ver parcelas de Cliente sem contrato', filtrado)
        self.assertNotIn('report-parcelas', analitico)
        self.assertIn('Nenhuma parcela com vencimento no período.', analitico)
        com_vencimento = self.client.get(rota, query_string={
            **filtros, 'visao': 'detalhado', 'inicio': '2024-01-31', 'fim': '2024-01-31',
        }).get_data(as_text=True)
        self.assertIn('report-parcelas', com_vencimento)
        self.assertIn('Contrato PAGAMENTO-ANTECIPADO', com_vencimento)

    def contrato(self, modalidade='comodato_variavel', codigo='TESTE'):
        c=ContratoFinanceiro(codigo=codigo,cliente='Bucar Engenharia',modalidade=modalidade,
            quantidade_parcelas=48,primeiro_vencimento=date(2024,1,31),base_mensal=Decimal('1800.00'),criado_por=1)
        gerar_parcelas(c);db.session.add(c);db.session.commit();return c

    def test_projecao_contrato_futuro_e_em_andamento(self):
        self.login(1)
        contrato = self.contrato()
        for i, parcela in enumerate(contrato.parcelas):
            parcela.vencimento = vencimento_mensal(date(2027, 1, 10), i)
        contrato.primeiro_vencimento = date(2027, 1, 10)
        db.session.commit()
        for hoje, meses in [(date(2026, 12, 30), ['01', '02', '03', '04']),
                            (date(2027, 3, 1), ['03', '04', '05', '06'])]:
            with patch('app.routes.financeiro.hoje_local', return_value=hoje):
                tela = self.client.get(f'/financeiro/contratos/{contrato.id}').text
                quadro = tela.split('id="projecao-contrato"', 1)[1].split('</section>', 1)[0]
                self.assertEqual(re.findall(r'<th scope="row">([^<]+)</th>', quadro),
                                 [mes + '/2027' for mes in meses])
                self.assertIn('>Próximos vencimentos</h3>', quadro)

    def test_saldo_projetado_confere_com_relatorio_e_exportacao(self):
        cliente = ClienteFinanceiro(nome='Teste de projeção', criado_por=1)
        db.session.add(cliente)
        db.session.commit()
        self.post('/financeiro/contratos/novo', cliente_id=str(cliente.id), modalidade='comodato_variavel',
                  primeiro_vencimento='2027-01-10', previsao_geracao='10000', tarifa_kwh='1')
        contrato = ContratoFinanceiro.query.one()
        for p, geracao, valor in zip(contrato.parcelas, ('291','350','388'), ('203,70','245','271,60')):
            url = f'/financeiro/parcelas/{p.id}'
            self.post(url+'/apurar', versao=p.versao, geracao_kwh=geracao)
            db.session.expire_all()
            self.post(url+'/receber', versao=p.versao, valor=valor, data_pagamento=hoje_local().isoformat())
            db.session.expire_all()
        args = f'quadro=comodato_variavel&contrato_id={contrato.id}&visao=resumo'
        for url in (f'contratos/{contrato.id}', f'lancamentos?contrato_id={contrato.id}', 'relatorios?'+args):
            html = self.client.get('/financeiro/'+url).text
            self.assertTrue('<span>A receber (projetado)</span><strong>R$ 32.535,88</strong>' in html, url)
            self.assertIn('R$ 720,30', html)
            self.assertIn('<span>Previsão inicial</span><strong>R$ 969.567,84</strong>', html)
            self.assertIn('<span>Projeção atualizada</span><strong>R$ 33.256,18</strong>', html)
            self.assertIn('343,00 kWh', html)
            self.assertIn('3,43%', html)
        csv = self.client.get('/financeiro/relatorios/exportar?'+args+'&formato=csv').text
        self.assertIn('A receber (projetado)', csv)
        self.assertIn('32535,88', csv)
        self.assertIn('969567,84', csv)
        arquivo = self.client.get('/financeiro/relatorios/exportar?'+args+'&formato=xlsx')
        planilha = load_workbook(io.BytesIO(arquivo.data), data_only=True).active
        coluna = next(c.column for linha in planilha for c in linha if c.value == 'A receber (projetado)')
        self.assertTrue(any(linha[coluna-1].value == 32535.88 for linha in planilha))
        self.assertEqual([cell.value for cell in planilha[1]][1:], [
            'Previsão inicial', 'Projeção atualizada', 'Recebido', 'A receber (projetado)', 'Em atraso'])
        self.assertEqual(planilha['C2'].value, 33256.18)
        self.assertEqual(planilha['B2'].value, 969567.84)
        proxima = contrato.parcelas[3]
        self.post(f'/financeiro/parcelas/{proxima.id}/apurar', versao=proxima.versao, geracao_kwh='10000')
        db.session.expire_all()
        from app.financeiro_service import projecao_variavel
        e = projecao_variavel(contrato)
        self.assertEqual(e['inicial'], Decimal('969567.84'))
        self.assertGreater(e['total'], Decimal('33256.18'))
        self.assertEqual(e['recebido'], Decimal('720.30'))
        self.assertEqual(e['saldo'], e['futuro'] + Decimal('7000'))

    def test_indicadores_de_contrato_e_medicao(self):
        cliente = ClienteFinanceiro(nome='Teste de indicadores', criado_por=1)
        for tipo in ('comodato_fixo', 'comodato_variavel'):
            contrato = self.contrato(tipo, tipo)
            contrato.cadastro_cliente = cliente
            db.session.commit()
            for url in (f'/financeiro/clientes/{cliente.id}', f'/financeiro/contratos/{contrato.id}',
                        f'/financeiro/lancamentos?contrato_id={contrato.id}'):
                html = self.client.get(url).get_data(as_text=True)
                self.assertNotIn('Lançamentos do cliente', html)
                exibir_medicao = tipo == 'comodato_variavel' and '/clientes/' not in url
                self.assertEqual('Aguardando medição' in html, exibir_medicao)
                for titulo in ('Recebido', 'A receber (projetado)' if exibir_medicao else 'A receber', 'Em atraso'):
                    self.assertIn(f'<span>{titulo}</span>', html)

    def test_lancamentos_modelo_isolado_e_com_vencimento(self):
        c = self.contrato()
        fixo = self.contrato('comodato_fixo', 'FIXO')
        fixo.cliente = 'Cliente somente fixo'
        for i, p in enumerate(c.parcelas):
            p.vencimento = hoje_local() + timedelta(days=i-1)
        db.session.commit()
        def buscar(**args):
            resposta = self.client.get('/financeiro/lancamentos', query_string=args)
            self.assertEqual(resposta.status_code, 200)
            return resposta.get_data(as_text=True)
        html = buscar(modalidade='comodato_variavel')
        self.assertIn('Bucar Engenharia', html)
        self.assertNotIn('Cliente somente fixo', html)
        self.assertIn('Cliente somente fixo', buscar(modalidade='comodato_fixo'))
        for i, status in enumerate(('Atrasado', 'Vence hoje', 'A vencer')):
            html = buscar(modalidade='comodato_variavel', situacao=status)
            for j, p in enumerate(c.parcelas[:3]):
                self.assertEqual(f'id="medicao-{p.id}"' in html, i == j)

    def test_medicao_contrato_sem_tarifa(self):
        c = self.contrato()
        p = c.parcelas[20]
        lista = self.client.get(f'/financeiro/lancamentos?contrato_id={c.id}').get_data(as_text=True)
        self.assertIn('Geração do mês (kWh)</th><th>Valor a pagar</th>', lista)
        self.assertNotIn('Lançar kWh', lista)
        self.assertNotIn('>Editar parcela</a>', lista)
        self.assertIn('>Registrar pagamento</a>', lista)
        url = f'/financeiro/parcelas/{p.id}'
        pagamento = self.client.get(url + '/lancamento?acao=receber').get_data(as_text=True)
        self.assertIn('Lançar kWh', pagamento)
        self.assertIn('>Editar parcela</a>', pagamento)
        tela = self.client.get(url + '/lancamento?acao=editar&medir=1').get_data(as_text=True)
        self.assertNotIn('name="tarifa_inicial"', tela)
        self.assertNotIn('name="vencimento"', tela)
        self.assertNotIn('name="observacao"', tela)
        self.assertIn('name="geracao_kwh"', tela)
        self.post(url + '/apurar', versao=p.versao, medir='1', geracao_kwh='abc')
        self.assertIsNone(p.geracao_kwh)
        p.valor_real = Decimal('1712.17')
        db.session.commit()
        salvo = self.post(url + '/apurar', versao=p.versao, medir='1', geracao_kwh='362', destino='lancamento')
        self.assertIn('/lancamento?acao=receber', salvo.location)
        self.assertFalse(p.recebimentos)
        self.assertIsNone(c.tarifa_kwh)
        self.assertEqual(p.valor_real, Decimal('255.93'))
        self.assertEqual(p.geracao_kwh, Decimal('362'))

    def test_pagamento_a_vista_exige_uma_parcela(self):
        cliente = ClienteFinanceiro(nome='Cliente à vista', ativo=True, criado_por=1)
        db.session.add(cliente)
        db.session.commit()
        dados = dict(cliente_id=cliente.id, modalidade='venda', primeiro_vencimento='2026-01-15',
                     base_mensal='100', quantidade_parcelas='2')
        for forma in ('À vista', 'A VISTA'):
            resposta = self.post('/financeiro/contratos/novo', **dados, forma_pagamento=forma)
            self.assertIn('Pagamento à vista deve ter exatamente uma parcela.', resposta.get_data(as_text=True))
        self.assertEqual(ContratoFinanceiro.query.count(), 0)
        resposta = self.post('/financeiro/contratos/novo', forma_pagamento='À vista',
                             **dict(dados, quantidade_parcelas='1'))
        self.assertEqual(resposta.status_code, 302)
        avista = ContratoFinanceiro.query.one()
        self.assertEqual(len(avista.parcelas), 1)
        self.assertEqual(avista.forma_pagamento, 'À vista')
        self.assertEqual(self.post('/financeiro/contratos/novo', **dados, forma_pagamento='Parcelado').status_code, 302)
        parcelado = ContratoFinanceiro.query.filter_by(forma_pagamento='Parcelado').one()
        self.post(f'/financeiro/contratos/{parcelado.id}/fornecedor', forma_pagamento='À vista')
        self.assertEqual(parcelado.forma_pagamento, 'Parcelado')

    def test_nota_fiscal_preenchida_exige_algarismo(self):
        cliente = ClienteFinanceiro(nome='Cliente NF', ativo=True, criado_por=1)
        db.session.add(cliente)
        db.session.commit()
        dados = dict(cliente_id=cliente.id, modalidade='venda', primeiro_vencimento='2026-01-15',
                     base_mensal='100', quantidade_parcelas='1')
        for nota in ('ABC', 'ABC-/'):
            resposta = self.post('/financeiro/contratos/novo', **dados, nota_kit=nota)
            self.assertIn('Informe pelo menos um número na NF.', resposta.get_data(as_text=True))
        self.assertEqual(ContratoFinanceiro.query.count(), 0)
        self.assertEqual(self.post('/financeiro/contratos/novo', **dados, nota_kit='NF-A/123').status_code, 302)
        parcela = ContratoFinanceiro.query.one().parcelas[0]
        self.assertEqual(parcela.nota_kit, 'NF-A/123')
        editar = self.client.get(f'/financeiro/parcelas/{parcela.id}/lancamento?acao=editar').get_data(as_text=True)
        self.assertNotIn('name="nota_kit"', editar)
        self.post(f'/financeiro/parcelas/{parcela.id}/apurar', versao=parcela.versao,
                  nota_kit='ABC', valor_real='100', observacao='Correção da NF')
        self.assertEqual(parcela.nota_kit, 'NF-A/123')

    def test_selecao_cliente_contrato_quitado_e_em_andamento(self):
        cliente = ClienteFinanceiro(nome='Bucar Engenharia Ltda', criado_por=1)
        db.session.add(cliente)
        pago = self.contrato('comodato_fixo', 'PAGO-1')
        pago.cadastro_cliente = cliente
        for p in pago.parcelas:
            p.recebimentos.append(RecebimentoFinanceiro(
                valor=p.previsao, data_pagamento=p.vencimento, criado_por=1))
        db.session.commit()
        url = f'/financeiro/lancamentos?cliente_id={cliente.id}'
        html = self.client.get(url).get_data(as_text=True)
        self.assertIn(cliente.nome, html)
        self.assertIn('>Quitado</span>', html)
        self.assertIn('>Abrir contrato</a>', html)
        self.assertNotIn('Editar pagamento', html)
        self.assertIn('Editar pagamento', self.client.get(
            f'/financeiro/lancamentos?contrato_id={pago.id}').get_data(as_text=True))
        aberto = self.contrato('comodato_fixo', 'ABERTO-2')
        aberto.cadastro_cliente = cliente
        db.session.commit()
        html = self.client.get(url).get_data(as_text=True)
        self.assertEqual(html.count('>Abrir contrato</a>'), 2)
        self.assertLess(html.index('ABERTO-2'), html.index('PAGO-1'))
        self.assertIn('>Em andamento</span>', html)

    def test_lancamentos_abrem_o_contrato_selecionado_do_cliente(self):
        from html import unescape

        fixo = self.contrato('comodato_fixo', 'FIXO-1')
        variavel = self.contrato('comodato_variavel', 'VARIAVEL-1')
        outro_fixo = self.contrato('comodato_fixo', 'FIXO-2')
        busca = self.client.get('/financeiro/lancamentos', query_string={'busca': fixo.cliente})
        html = busca.get_data(as_text=True)
        self.assertEqual(busca.status_code, 200)
        self.assertIn('>FIXO-1', html)
        self.assertIn('>FIXO-2', html)
        self.assertNotIn('<th>Parcela</th>', html)
        link = re.search(rf'href="([^"]*contrato_id={variavel.id}(?:&amp;[^"]*)?)"', html)
        self.assertIsNotNone(link)
        detalhe = self.client.get(unescape(link.group(1))).get_data(as_text=True)
        self.assertIn('VARIAVEL-1', detalhe)
        self.assertNotIn('name="modalidade"', detalhe)
        self.assertNotIn('data-fin-voltar', detalhe)
        self.assertNotIn('<th>Valor apurado</th>', detalhe)
        self.assertNotIn('FIXO-1', detalhe)
        self.assertNotIn(outro_fixo.codigo, detalhe)
        volta = re.search(r'href="([^"]+)">Contratos do cliente</a>', detalhe)
        self.assertIsNotNone(volta)
        self.assertIn('>FIXO-1', self.client.get(unescape(volta.group(1))).get_data(as_text=True))

    def test_editar_observacao_de_parcela_paga_preserva_o_recebimento(self):
        contrato = self.contrato('comodato_fixo')
        parcela = contrato.parcelas[0]
        parcela.observacao = 'Nota Cancelada'
        parcela.recebimentos.append(RecebimentoFinanceiro(
            valor=Decimal('0.00'), data_pagamento=date(2024, 2, 1), criado_por=1,
        ))
        db.session.commit()
        pagina = self.client.get(f'/financeiro/contratos/{contrato.id}').get_data(as_text=True)
        tabela = pagina.split('Parcelas do contrato', 1)[1].split('</table>', 1)[0]
        self.assertIn('<th>Valor</th><th>Recebido</th>', tabela)
        self.assertNotIn('Nota Cancelada', tabela)
        self.assertNotIn('>Pago<', tabela)
        self.assertIn('Nota Cancelada', self.client.get(
            f'/financeiro/parcelas/{parcela.id}/lancamento?acao=observacao').get_data(as_text=True))
        relatorio = self.client.get('/financeiro/relatorios', query_string={'contrato_id': contrato.id}).get_data(as_text=True)
        self.assertIn('<th scope="col">Observação</th>', relatorio)
        self.assertIn('Nota Cancelada', relatorio)
        resposta = self.post(f'/financeiro/parcelas/{parcela.id}/observacao', versao=parcela.versao,
                            observacao_parcela='Nota Cancelada. Conferida no Excel.')
        self.assertEqual(resposta.status_code, 302)
        self.assertEqual(parcela.observacao, 'Nota Cancelada. Conferida no Excel.')
        self.assertEqual(parcela.valor_real, Decimal('1800.00'))
        self.assertEqual(parcela.recebimentos[0].valor, Decimal('0.00'))
        self.assertEqual(parcela.recebimentos[0].data_pagamento, date(2024, 2, 1))
        self.assertIn('Nota Cancelada', EventoFinanceiro.query.filter_by(acao='observacao').one().detalhe)

    def test_previsao_transicao_fixed_and_month_end(self):
        c=self.contrato()
        self.assertEqual(c.parcelas[35].previsao,Decimal('1260'))
        self.assertEqual(c.parcelas[36].previsao,Decimal('900'))
        self.assertEqual(c.parcelas[37].previsao,Decimal('900'))
        self.assertIsNone(c.parcelas[36].valor_real)
        self.assertEqual(c.parcelas[1].vencimento,date(2024,2,29))
        self.assertEqual(c.parcelas[2].vencimento,date(2024,3,31))
        fixo=self.contrato('comodato_fixo','FIXO')
        self.assertEqual(fixo.parcelas[36].valor_real,Decimal('1800'))
        self.assertEqual(vencimento_mensal(date(2026,12,10),1),date(2027,1,10))

    def test_busca_sem_acentos(self):
        cliente=ClienteFinanceiro(nome='João Conceição',ativo=True,criado_por=1)
        db.session.add(cliente);db.session.flush()
        c=self.contrato()
        c.cliente_id=cliente.id
        db.session.commit()
        for termo in ['joao', 'JOAO', 'João', 'conceicao']:
            for rota in ['/financeiro/clientes', '/financeiro/contratos', '/financeiro/consultas']:
                resposta=self.client.get(rota,query_string={'busca':termo})
                self.assertEqual(resposta.status_code,200)
                self.assertIn('João Conceição',resposta.get_data(as_text=True))
        resposta=self.client.get('/financeiro/clientes',query_string={'busca':'inexistente'})
        html = resposta.get_data(as_text=True)
        self.assertIn('Nenhum cliente encontrado', html)
        self.assertNotIn('>João Conceição</a>', html)

    def test_cinco_clientes_calendario_e_renegociacao(self):
        hoje = hoje_local()
        tipos = ('venda', 'venda_avulsa', 'manutencao', 'comodato_fixo', 'comodato_variavel')
        for indice, tipo in enumerate(tipos, 1):
            nome = f'Cliente solar {indice}'
            self.post('/financeiro/clientes/novo', nome=nome, ativo='1')
            cliente = ClienteFinanceiro.query.filter_by(nome=nome).one()
            quantidade = {'comodato_variavel': 168, 'comodato_fixo': 60, 'venda_avulsa': 1}.get(tipo, 5)
            datas = [vencimento_mensal(hoje, i - 1).isoformat() for i in range(quantidade)]
            dados = dict(cliente_id=str(cliente.id), codigo=f'SOLAR-{indice}', modalidade=tipo,
                         quantidade_parcelas=str(quantidade), calendario='1', vencimentos=datas,
                         valor_total='5000,01' if tipo != 'comodato_variavel' else '', base_mensal='1800')
            if tipo == 'comodato_fixo':
                dados.update(primeiro_vencimento=datas[0], valor_total='5000', base_mensal='1000')
                dados.pop('quantidade_parcelas')
                dados.pop('calendario')
                dados.pop('vencimentos')
            resposta = self.post('/financeiro/contratos/novo', **dados)
            self.assertEqual(resposta.status_code, 302)
            contrato = ContratoFinanceiro.query.filter_by(codigo=f'SOLAR-{indice}').one()
            self.assertEqual([p.vencimento.isoformat() for p in contrato.parcelas], datas)
            if tipo == 'comodato_variavel':
                self.assertEqual(contrato.parcelas[35].previsao, Decimal('1260.00'))
                self.assertEqual(contrato.parcelas[36].previsao, Decimal('900.00'))
                self.assertIsNone(contrato.parcelas[0].valor_real)
            else:
                esperado = Decimal('60000') if tipo == 'comodato_fixo' else Decimal('5000.01')
                self.assertEqual(resumo(contrato.parcelas)['apurado'], esperado)

        venda = ContratoFinanceiro.query.filter_by(modalidade='venda').one()
        origem, *seguintes = venda.parcelas
        self.assertEqual(situacao(origem), 'Atrasado')
        datas = [vencimento_mensal(hoje, i + 1) for i in range(4)]
        alteracoes = {f'vencimento_{p.id}': data.isoformat() for p, data in zip(seguintes, datas)}
        alteracoes.update({f'versao_{p.id}': p.versao for p in seguintes})
        pagamento = dict(versao=origem.versao, valor='500', data_pagamento=hoje.isoformat(),
                         motivo_diferenca='Pagamento parcial combinado', **alteracoes)
        self.post(f'/financeiro/parcelas/{origem.id}/receber',
                  vencimento_saldo=datas[-1].isoformat(), **pagamento)
        self.assertEqual(len(venda.parcelas), 5)
        self.assertFalse(origem.recebimentos)
        self.assertNotEqual(seguintes[0].vencimento, datas[0])
        fim = vencimento_mensal(hoje, 5)
        self.post(f'/financeiro/parcelas/{origem.id}/receber',
                  vencimento_saldo=fim.isoformat(), **pagamento)
        self.assertEqual(venda.quantidade_parcelas, 6)
        self.assertEqual([p.vencimento for p in venda.parcelas[1:]], [*datas, fim])
        self.assertEqual(resumo(venda.parcelas)['recebido'], Decimal('500.00'))
        self.assertEqual(resumo(venda.parcelas)['aberto'], Decimal('4500.01'))
        self.assertEqual(venda.parcelas[-1].valor_real, Decimal('500.01'))
        self.post(f'/financeiro/parcelas/{origem.id}/receber', vencimento_saldo=fim.isoformat(), **pagamento)
        self.assertEqual(venda.quantidade_parcelas, 6)

        manutencao = ContratoFinanceiro.query.filter_by(modalidade='manutencao').one()
        primeira, segunda, *_ = manutencao.parcelas
        nova_data = hoje + timedelta(days=1)
        self.post(f'/financeiro/parcelas/{primeira.id}/receber', versao=primeira.versao,
                  valor=str(primeira.valor_real), data_pagamento=hoje.isoformat(),
                  **{f'vencimento_{segunda.id}': nova_data.isoformat(), f'versao_{segunda.id}': segunda.versao})
        self.assertEqual(segunda.vencimento, nova_data)
        self.assertEqual(len(manutencao.parcelas), 5)
        avulsa = ContratoFinanceiro.query.filter_by(modalidade='venda_avulsa').one()
        unica = avulsa.parcelas[0]
        self.post(f'/financeiro/parcelas/{unica.id}/receber', versao=unica.versao,
                  valor=str(unica.valor_real), data_pagamento=hoje.isoformat())
        self.assertEqual(situacao(unica), 'Pago')

        quitacao = f'/financeiro/contratos/{venda.id}/quitar'
        self.assertEqual(self.client.get(quitacao).status_code, 200)
        versoes = ','.join(f'{p.id}:{p.versao}' for p in venda.parcelas if not p.recebimentos)
        self.post(quitacao, versoes=versoes, data_pagamento=hoje.isoformat())
        self.assertEqual(resumo(venda.parcelas)['recebido'], Decimal('5000.01'))
        self.assertEqual(resumo(venda.parcelas)['aberto'], 0)
        relatorio = self.client.get(f'/financeiro/relatorios?cliente_id={venda.cliente_id}')
        html = relatorio.get_data(as_text=True)
        self.assertIn(f'<h1>{venda.nome_cliente}</h1>', html)
        self.assertNotIn('Mais filtros', html)
        self.assertIn('id="visao"', html)
        self.assertIn('Mês atual e próximos três meses', html)

    def test_novo_lancamento_com_valores_por_parcela(self):
        self.post('/financeiro/clientes/novo', nome='Cliente parcelas personalizadas', ativo='1')
        cliente = ClienteFinanceiro.query.one()
        dados = dict(cliente_id=str(cliente.id), modalidade='venda', quantidade_parcelas='2', calendario='1',
                     vencimentos=['2027-01-10', '2027-02-15'], valores_parcelas=['250', '750'])
        self.assertEqual(self.post('/financeiro/contratos/novo', valor_total='1200', **dados).status_code, 200)
        self.assertEqual(ContratoFinanceiro.query.count(), 0)
        self.assertEqual(self.post('/financeiro/contratos/novo', **dados).status_code, 302)
        contrato = ContratoFinanceiro.query.one()
        self.assertEqual(contrato.valor_total, Decimal('1000'))
        self.assertEqual([p.valor_real for p in contrato.parcelas], [Decimal('250'), Decimal('750')])

    def test_novo_comodato_fixo_calcula_parcelas_a_partir_do_cabecalho(self):
        self.post('/financeiro/clientes/novo', nome='Cliente comodato fixo', ativo='1')
        cliente = ClienteFinanceiro.query.one()
        formulario = self.client.get('/financeiro/contratos/novo?modalidade=comodato_fixo').get_data(as_text=True)
        for campo in ('base_mensal', 'primeiro_vencimento', 'valor_total'):
            self.assertIn(f'name="{campo}"', formulario)
        for campo in ('forma_pagamento', 'quantidade_parcelas', 'vencimentos', 'valores_parcelas'):
            self.assertNotIn(f'name="{campo}"', formulario)
        resposta = self.post('/financeiro/contratos/novo', cliente_id=str(cliente.id), modalidade='comodato_fixo',
                             base_mensal='100,00', primeiro_vencimento='2027-01-31', valor_total='250,00')
        self.assertEqual(resposta.status_code, 302)
        contrato = ContratoFinanceiro.query.one()
        self.assertEqual(contrato.quantidade_parcelas, 60)
        self.assertEqual(contrato.valor_total, Decimal('6000.00'))
        self.assertIsNone(contrato.forma_pagamento)
        self.assertEqual(len(contrato.parcelas), 60)
        self.assertEqual(contrato.parcelas[1].vencimento, date(2027, 2, 28))
        self.assertEqual(contrato.parcelas[-1].vencimento, date(2031, 12, 31))
        self.assertTrue(all(p.valor_real == Decimal('100') for p in contrato.parcelas))
        ficha = self.client.get(f'/financeiro/contratos/{contrato.id}').get_data(as_text=True)
        listagem = self.client.get(f'/financeiro/lancamentos?contrato_id={contrato.id}').get_data(as_text=True)
        self.assertNotIn('<th>Valor previsto</th>', ficha)
        self.assertNotIn('<th>Valor previsto</th>', listagem)

    def test_previsao_comodato_reajusta_tarifa_a_cada_12_parcelas(self):
        base = Decimal('1000')
        for numero, esperado in ((1, '700.00'), (12, '700.00'), (13, '707.00'),
                                 (25, '714.07'), (36, '714.07'), (37, '515.15')):
            self.assertEqual(previsao_comodato_reajustado(base, numero), Decimal(esperado))
        self.assertEqual(previsao_comodato_reajustado(base, 1, Decimal('2.00')), Decimal('1400.00'))
        base_contratada = Decimal('10000')
        for numero, esperado in ((1, '7000.00'), (13, '7070.00'), (25, '7140.70'), (37, '5151.51')):
            self.assertEqual(previsao_comodato_reajustado(base_contratada, numero), Decimal(esperado))

    def test_novo_comodato_variavel_gera_calendario_e_previsoes(self):
        self.post('/financeiro/clientes/novo', nome='Cliente com previsão de geração', ativo='1')
        cliente = ClienteFinanceiro.query.one()
        formulario = self.client.get('/financeiro/contratos/novo?modalidade=comodato_variavel')
        html = formulario.get_data(as_text=True)
        self.assertIn('Base de geração contratada (kWh)', html)
        self.assertNotIn('Base de geração contratada (R$)', html)
        for campo in ('previsao_geracao', 'primeiro_vencimento', 'tarifa_kwh'):
            self.assertIn(f'name="{campo}"', html)
        self.assertNotIn('name="quantidade_parcelas"', html)
        for campo in ('forma_pagamento', 'valor_total', 'valores_parcelas', 'prazo', 'prazo_unidade'):
            self.assertNotIn(f'name="{campo}"', html)
        dados = dict(cliente_id=str(cliente.id), modalidade='comodato_variavel',
                     prazo='4', prazo_unidade='anos', primeiro_vencimento='2027-01-31',
                     previsao_geracao='1.000,00', tarifa_kwh='2,00')
        invalido = self.post('/financeiro/contratos/novo', **dict(dados, tarifa_kwh='0'))
        self.assertEqual(invalido.status_code, 200)
        self.assertEqual(ContratoFinanceiro.query.count(), 0)
        resposta = self.post('/financeiro/contratos/novo', **dados)
        self.assertEqual(resposta.status_code, 302)
        contrato = ContratoFinanceiro.query.one()
        self.assertIsNone(contrato.valor_total)
        self.assertIsNone(contrato.forma_pagamento)
        self.assertEqual(contrato.previsao_geracao, Decimal('1000.00'))
        self.assertEqual(contrato.tarifa_kwh, Decimal('2.00'))
        self.assertEqual(contrato.quantidade_parcelas, 168)
        self.assertEqual(len(contrato.parcelas), 168)
        self.assertEqual(contrato.parcelas[1].vencimento, date(2027, 2, 28))
        self.assertEqual(contrato.parcelas[2].vencimento, date(2027, 3, 31))
        for numero, previsto in ((1, '1400.00'), (13, '1414.00'), (25, '1428.14'),
                                 (36, '1428.14'), (37, '1030.30'), (48, '1030.30')):
            self.assertEqual(contrato.parcelas[numero - 1].previsao, Decimal(previsto))
        self.assertTrue(all(p.valor_real is None for p in contrato.parcelas))
        ficha = self.client.get(resposta.location).get_data(as_text=True)
        self.assertIn('Base de geração contratada</dt><dd>1.000,00 kWh', ficha)
        self.assertNotIn('/kWh', ficha)
        self.assertNotIn('Valor total do contrato', ficha)
        colunas = r'<th>Valor previsto</th>\s*<th>Valor pago</th><th>Data do pagamento</th>'
        self.assertRegex(ficha, colunas)

        primeira = contrato.parcelas[0]
        self.post(f'/financeiro/parcelas/{primeira.id}/apurar', versao=primeira.versao, valor_real='650')
        self.post(f'/financeiro/parcelas/{primeira.id}/receber', versao=primeira.versao,
                  valor='650', data_pagamento=hoje_local().isoformat())
        db.session.expire_all()
        self.assertFalse(primeira.recebimentos)
        self.assertIsNone(primeira.valor_real)
        self.post(f'/financeiro/parcelas/{primeira.id}/apurar', versao=primeira.versao, geracao_kwh='500')
        self.post(f'/financeiro/parcelas/{primeira.id}/receber', versao=primeira.versao,
                  valor='700', data_pagamento=hoje_local().isoformat())
        db.session.expire_all()
        self.assertEqual(contrato.quantidade_parcelas, 168)
        self.assertEqual(contrato.parcelas[-1].numero, 168)
        self.assertEqual(contrato.parcelas[-1].vencimento, date(2040, 12, 31))
        listagem = self.client.get(f'/financeiro/lancamentos?contrato_id={contrato.id}').get_data(as_text=True)
        self.assertRegex(listagem, colunas)
        datas_pagamento = re.escape(hoje_local().strftime('%d/%m/%Y'))
        self.assertRegex(listagem, rf'<td>R\$ 1\.400,00\s*</td>\s*<td><small class="text-nowrap">R\$ 700,00</small></td>\s*<td>{datas_pagamento}</td>')

        for numero, esperado in ((12, '700.00'), (13, '707.00'), (25, '714.07'), (37, '515.15')):
            parcela = contrato.parcelas[numero - 1]
            url = f'/financeiro/parcelas/{parcela.id}'
            tela = self.client.get(url + '/lancamento?acao=editar')
            self.assertNotIn(b'Leitura real', tela.data)
            self.assertIn(b'name="geracao_kwh"', tela.data)
            self.assertIn(b'>Salvar</button>', tela.data)
            self.assertNotIn(b'Salvar e registrar', tela.data)
            self.assertIn(f'id="medicao-{parcela.id}"', listagem)
            salvo = self.post(url + '/apurar', versao=parcela.versao, geracao_kwh='500,00', valor_real='1', destino='lancamento')
            self.assertIn(url + '/lancamento', salvo.location)
            db.session.expire_all()
            self.assertEqual(parcela.geracao_kwh, Decimal('500'))
            self.assertEqual(parcela.valor_real, Decimal(esperado))
        lista = self.client.get(f'/financeiro/lancamentos?contrato_id={contrato.id}').get_data(as_text=True)
        self.assertIn('Geração do mês (kWh)</th><th>Valor a pagar</th>', lista)
        self.assertNotIn('name="geracao_kwh"', lista)
        self.assertNotIn('>Salvar</button>', lista)
        self.assertIn('R$ 707,00', lista)
        self.assertNotIn('Medição R$ 707,00', lista)
        from app.financeiro_service import projecao_variavel
        estimativa = projecao_variavel(contrato)
        pendentes = [p for p in contrato.parcelas if p.valor_real is None]
        self.assertEqual(estimativa['mensal'], Decimal('700.00'))
        self.assertEqual(estimativa['futuro'], (sum(p.previsao for p in pendentes)
                                                * estimativa['realizado'] / estimativa['previsto']).quantize(Decimal('.01')))
        self.assertEqual(contrato.parcelas[12].previsao, Decimal('1414.00'))

    def test_comodato_variavel_calcula_previsao_a_partir_do_total(self):
        self.post('/financeiro/clientes/novo', nome='Cliente de comodato', ativo='1')
        cadastro = ClienteFinanceiro.query.one()
        quantidade = 168
        datas = [vencimento_mensal(date(2026, 12, 19), i).isoformat() for i in range(quantidade)]
        resposta = self.post('/financeiro/contratos/novo', cliente_id=str(cadastro.id), modalidade='comodato_variavel',
                             calendario='1', quantidade_parcelas=quantidade, valor_total='15.750,00', vencimentos=datas)
        self.assertEqual(resposta.status_code, 302)
        contrato = ContratoFinanceiro.query.one()
        self.assertEqual(contrato.base_mensal, Decimal('93.75'))
        self.assertEqual(contrato.parcelas[35].previsao, Decimal('65.63'))
        self.assertEqual(contrato.parcelas[36].previsao, Decimal('46.88'))
        self.assertIsNone(contrato.parcelas[36].valor_real)

    def test_comodato_variavel_soma_bases_individuais(self):
        self.post('/financeiro/clientes/novo', nome='Cliente com bases individuais', ativo='1')
        cadastro = ClienteFinanceiro.query.one()
        datas = [vencimento_mensal(date(2027, 1, 10), i).isoformat() for i in range(168)]
        resposta = self.post('/financeiro/contratos/novo', cliente_id=str(cadastro.id),
                             modalidade='comodato_variavel', calendario='1', quantidade_parcelas='168',
                             vencimentos=datas, valores_parcelas=['100,00'] * 35 + ['250,05', '350,05'] + ['100,00'] * 131)
        self.assertEqual(resposta.status_code, 302)
        contrato = ContratoFinanceiro.query.one()
        self.assertEqual(contrato.valor_total, Decimal('17200.10'))
        self.assertEqual(contrato.parcelas[35].previsao, Decimal('175.04'))
        self.assertEqual(contrato.parcelas[36].previsao, Decimal('175.03'))
        self.assertTrue(all(parcela.valor_real is None for parcela in contrato.parcelas))

    def test_apurar_e_receber_variavel_juntos(self):
        c = self.contrato()
        p = c.parcelas[0]
        url = f'/financeiro/parcelas/{p.id}'
        for pagina in (f'/financeiro/contratos/{c.id}', f'/financeiro/lancamentos?contrato_id={c.id}'):
            self.assertIn(url + '/lancamento?acao=receber', self.client.get(pagina).get_data(as_text=True))
        tela = self.client.get(url + '/lancamento?acao=receber').get_data(as_text=True)
        self.assertNotIn('name="valor_apurado"', tela)
        self.assertIn('name="registrar_leitura"', tela)
        self.assertIn('1.260,00', tela)
        dados = dict(versao=p.versao, valor='900', data_pagamento=hoje_local().isoformat())
        self.post(url + '/receber', **dados)
        self.post(url + '/receber', **dict(dados, registrar_leitura='1', data_pagamento='invalida'))
        db.session.expire_all()
        self.assertIsNone(p.valor_real)
        self.assertFalse(p.recebimentos)
        self.post(url + '/receber', **dados, registrar_leitura='1')
        db.session.expire_all()
        self.assertEqual(p.valor_real, Decimal('900'))
        self.assertEqual(p.recebimentos[0].valor, Decimal('900'))
        self.assertEqual(p.previsao, Decimal('1260'))
        url_lista = f'/financeiro/lancamentos?contrato_id={c.id}'
        self.assertEqual(self.client.get(url_lista).get_data(as_text=True).split('1/48</td>')[1].split('</tr>')[0].count('R$ 900,00'), 1)
        c.parcelas[1].valor_real = Decimal('780')
        db.session.commit()
        self.assertIn('Medição R$ 780,00', self.client.get(url_lista).get_data(as_text=True))

    def test_pagamento_parcial_do_contrato_cobre_varias_parcelas(self):
        contrato = self.contrato(modalidade='venda')
        abertas = contrato.parcelas[:]
        ultimo = abertas[-1].vencimento
        versoes = ','.join(f'{p.id}:{p.versao}' for p in abertas)
        url = f'/financeiro/contratos/{contrato.id}/quitar'
        pagamento = dict(versoes=versoes, valor='4.000,00', data_pagamento=hoje_local().isoformat())
        self.post(url, **pagamento)
        self.assertFalse(abertas[0].recebimentos)
        self.post(url, motivo_diferenca='Pagamento parcial do contrato', **pagamento)
        db.session.expire_all()
        self.assertEqual([p.recebimentos[0].valor for p in contrato.parcelas[:3]],
                         [Decimal('1800'), Decimal('1800'), Decimal('400')])
        self.assertFalse(contrato.parcelas[3].recebimentos)
        self.assertEqual(contrato.parcelas[-1].valor_real, Decimal('1400'))
        self.assertEqual(contrato.parcelas[-1].vencimento, vencimento_mensal(ultimo, 1))
        self.assertEqual(resumo(contrato.parcelas)['aberto'], Decimal('82400'))

    def test_corrigir_recebimento_preserva_contrato_e_exibe_desconto_no_relatorio(self):
        cliente = ClienteFinanceiro(nome='Cliente acerto de recebimento', criado_por=1)
        db.session.add(cliente)
        db.session.flush()
        inicio = hoje_local() + timedelta(days=1)
        datas = [vencimento_mensal(inicio, indice).isoformat() for indice in range(4)]
        self.post('/financeiro/contratos/novo', cliente_id=str(cliente.id), modalidade='venda',
                  quantidade_parcelas='3', calendario='1',
                  vencimentos=datas[:3],
                  valores_parcelas=['4000', '3000', '3000'])
        contrato = ContratoFinanceiro.query.one()
        parcela = contrato.parcelas[0]
        hoje = hoje_local().isoformat()
        self.post(f'/financeiro/parcelas/{parcela.id}/apurar', versao=parcela.versao,
                  valor_real='3000', observacao='Alteracao sem redistribuir saldo')
        db.session.expire_all()
        self.assertEqual(parcela.valor_real, Decimal('4000'))
        self.post(f'/financeiro/parcelas/{parcela.id}/receber', versao=parcela.versao,
                  valor='4000', data_pagamento=hoje)
        db.session.expire_all()
        pagina = self.client.get(f'/financeiro/lancamentos?contrato_id={contrato.id}').get_data(as_text=True)
        for texto in ('Valor total do contrato', '10.000,00', '4.000,00', 'Editar pagamento'):
            self.assertIn(texto, pagina)
        self.assertNotIn('Saldo em aberto', pagina)
        self.assertIn('<span>A receber</span><strong>R$ 6.000,00</strong>', pagina)
        edicao = self.client.get(f'/financeiro/parcelas/{parcela.id}/lancamento?acao=corrigir').get_data(as_text=True)
        self.assertEqual(edicao.count('Valor recebido (R$)'), 1)
        for texto in ('Valor registrado', 'Valor total do contrato', 'Vence em'):
            self.assertNotIn(texto, edicao)

        url = f'/financeiro/parcelas/{parcela.id}/corrigir-recebimento'
        dados = dict(versao=parcela.versao, valor_recebido='3000', motivo='Erro de digitacao')
        self.post(url, **dados)
        db.session.expire_all()
        self.assertEqual(parcela.recebimentos[0].valor, Decimal('4000'))
        self.post(url, **dados, destino_diferenca='transferir', vencimento_diferenca=datas[3])
        db.session.expire_all()
        valores = resumo(contrato.parcelas)
        self.assertEqual(contrato.valor_total, Decimal('10000'))
        self.assertEqual(valores['recebido'], Decimal('3000'))
        self.assertEqual(valores['aberto'], Decimal('7000'))
        self.assertEqual(valores['desconto'], Decimal('0'))
        self.assertEqual(contrato.parcelas[-1].valor_real, Decimal('1000'))
        self.assertEqual(parcela.recebimentos[0].data_pagamento.isoformat(), hoje)
        evento = EventoFinanceiro.query.filter_by(acao='correcao_recebimento').one()
        self.assertIn('4000.00 para 3000.00', evento.detalhe)

        parcela_saldo = contrato.parcelas[-1]
        chave_saldo = f'{parcela_saldo.id}:{parcela_saldo.versao}'
        corrigir_para_4000 = dict(versao=parcela.versao, valor_recebido='4000', motivo='Conferencia do comprovante')
        self.post(url, **corrigir_para_4000)
        db.session.expire_all()
        self.assertEqual(parcela.recebimentos[0].valor, Decimal('3000'))
        self.post(url, **corrigir_para_4000, revogar_saldo=chave_saldo)
        db.session.expire_all()
        valores = resumo(contrato.parcelas)
        self.assertEqual(contrato.quantidade_parcelas, 3)
        self.assertEqual(contrato.valor_total, Decimal('10000'))
        self.assertEqual(valores['recebido'], Decimal('4000'))
        self.assertEqual(valores['aberto'], Decimal('6000'))
        self.assertEqual(valores['previsao'], Decimal('10000'))
        self.assertEqual(EventoFinanceiro.query.filter_by(acao='saldo_revogado').count(), 1)

        self.post(url, **dict(dados, versao=parcela.versao), destino_diferenca='transferir',
                  vencimento_diferenca=datas[3])
        db.session.expire_all()
        parcela_saldo = contrato.parcelas[-1]
        chave_saldo = f'{parcela_saldo.id}:{parcela_saldo.versao}'
        self.post(f'/financeiro/parcelas/{parcela_saldo.id}/observacao',
                  versao=parcela_saldo.versao, observacao_parcela='Saldo conferido')
        self.post(url, versao=parcela.versao, valor_recebido='4000', motivo='Conferencia',
                  revogar_saldo=chave_saldo)
        db.session.expire_all()
        self.assertEqual(parcela.recebimentos[0].valor, Decimal('3000'))
        self.assertEqual(contrato.quantidade_parcelas, 4)

        versoes = ','.join(f'{p.id}:{p.versao}' for p in contrato.parcelas if not p.recebimentos)
        self.post(f'/financeiro/contratos/{contrato.id}/quitar', versoes=versoes, valor='6500',
                  data_pagamento=hoje, quitar_com_desconto='1', motivo_desconto='Acordo aprovado')
        db.session.expire_all()
        valores = resumo(contrato.parcelas)
        self.assertEqual(valores['recebido'], Decimal('9500'))
        self.assertEqual(valores['aberto'], Decimal('0'))
        self.assertEqual(valores['desconto'], Decimal('500'))
        self.assertEqual(EventoFinanceiro.query.filter_by(acao='desconto_quitacao').count(), 1)
        relatorio = self.client.get(f'/financeiro/relatorios?contrato_id={contrato.id}&tipo=recebimentos')
        html = relatorio.get_data(as_text=True)
        self.assertIn('Quitada com desconto', html)
        self.assertIn('9.500,00', html)
        self.assertIn('500,00', html)

    def test_cancelar_desconto_em_aberto(self):
        c = ContratoFinanceiro(codigo='CANCELAR', cliente='Cliente teste', modalidade='comodato_fixo',
            quantidade_parcelas=2, primeiro_vencimento=hoje_local(), base_mensal=Decimal('500'),
            valor_total=Decimal('1000'), criado_por=1)
        gerar_parcelas(c)
        db.session.add(c)
        db.session.commit()
        p = c.parcelas[0]
        base = f'/financeiro/parcelas/{p.id}'
        cancelar = base + '/cancelar-desconto'
        editar = base + '/lancamento?acao=editar'
        self.assertNotIn(cancelar, self.client.get(editar).get_data(as_text=True))
        def ajustar(tipo, valor):
            self.post(f'/financeiro/contratos/{c.id}/ajustar/{tipo}?parcela_id={p.id}',
                      versao=p.versao, valor=valor, motivo='Acordo')
            db.session.expire_all()
        ajustar('desconto', '20')
        html = self.client.get(editar).get_data(as_text=True)
        self.assertIn(cancelar, html)
        self.assertIn('voltará a R$ 500,00', html)
        versao = p.versao
        ajustar('desconto', '10')
        self.assertIn('>Confirmar</button>', html)
        self.post(cancelar, versao=versao, motivo='Tela antiga')
        for motivo in ('', '   ', 'a' * 501):
            self.post(cancelar, versao=p.versao, motivo=motivo)
            db.session.expire_all()
            self.assertEqual(p.valor_real, 470)
        db.session.expire_all()
        self.assertEqual(p.valor_real, 470)
        self.post(cancelar, versao=p.versao, motivo='Cliente desistiu da antecipação')
        db.session.expire_all()
        evento = EventoFinanceiro.query.filter_by(acao='cancelar_desconto').one()
        self.assertIn('Cliente desistiu da antecipação', evento.detalhe)
        self.assertEqual((p.valor_real, p.desconto_concedido), (500, 0))
        self.assertFalse(p.recebimentos)
        self.assertNotIn(cancelar, self.client.get(editar).get_data(as_text=True))
        self.post(cancelar, versao=p.versao, motivo='Reenvio')
        ajustar('juros', '15')
        ajustar('desconto', '20')
        self.post(cancelar, versao=p.versao, motivo='Fim da promoção')
        db.session.expire_all()
        self.assertEqual((p.valor_real, p.juros), (515, 15))
        ajustar('desconto', '15')
        self.post(base + '/receber', versao=p.versao, valor='500', data_pagamento=hoje_local().isoformat())
        db.session.expire_all()
        self.assertTrue(p.recebimentos)
        self.post(cancelar, versao=p.versao, motivo='Parcela paga')
        db.session.expire_all()
        self.assertEqual(p.desconto_concedido, 15)
        self.assertEqual(EventoFinanceiro.query.filter_by(acao='cancelar_desconto').count(), 2)

    def test_desconto_e_juros_alteram_somente_a_parcela_escolhida(self):
        cliente = ClienteFinanceiro(nome='Cliente com ajuste de saldo', criado_por=1)
        db.session.add(cliente)
        db.session.flush()
        datas = [vencimento_mensal(hoje_local(), i + 1).isoformat() for i in range(3)]
        self.post('/financeiro/contratos/novo', cliente_id=str(cliente.id), modalidade='venda',
                  quantidade_parcelas='3', calendario='1', vencimentos=datas,
                  valores_parcelas=['4000', '3000', '3000'])
        contrato = ContratoFinanceiro.query.one()
        url = f'/financeiro/contratos/{contrato.id}/ajustar'
        primeira, segunda, _ = contrato.parcelas
        versao = primeira.versao
        sem_parcela = self.post(f'{url}/desconto', versao=versao, valor='1000', motivo='Acordo comercial')
        self.assertEqual(sem_parcela.status_code, 404)
        resposta = self.post(f'{url}/desconto?parcela_id={primeira.id}', versao=versao,
                             valor='1000', motivo='Acordo comercial')
        self.assertEqual(resposta.location, f'/financeiro/lancamentos?contrato_id={contrato.id}')
        tela = self.client.get(resposta.location).get_data(as_text=True)
        self.assertIn('Desconto aplicado na parcela 1 (R$ 1.000,00)', tela)
        self.assertIn('de R$ 4.000,00 para R$ 3.000,00', tela)
        self.assertNotIn('Motivo da alteração', tela)
        self.assertNotIn('Desconto aplicado na parcela', self.client.get(resposta.location).get_data(as_text=True))
        db.session.expire_all()
        self.assertEqual([p.valor_real for p in contrato.parcelas], [Decimal('3000')] * 3)
        self.post(f'{url}/desconto?parcela_id={primeira.id}', versao=versao,
                  valor='1000', motivo='Reenvio da tela antiga')
        db.session.expire_all()
        self.post(f'{url}/juros?parcela_id={segunda.id}', versao=segunda.versao,
                  unidade='percentual', valor='3,33', motivo='Juros por atraso')
        db.session.expire_all()
        self.assertEqual([p.valor_real for p in contrato.parcelas], list(map(Decimal, ['3000', '3099.90', '3000'])))
        valores = resumo_contrato(contrato)
        self.assertEqual((valores['total'], valores['soma_parcelas'], valores['aberto'],
                          valores['desconto'], valores['juros'], valores['recebido']),
                         (Decimal('10000'), Decimal('10000'), Decimal('9099.90'),
                          Decimal('1000'), Decimal('99.90'), Decimal('0')))
        self.assertFalse(valores['divergente'])
        self.assertEqual(EventoFinanceiro.query.filter_by(acao='ajuste_desconto').one().parcela_id, primeira.id)
        self.assertEqual(EventoFinanceiro.query.filter_by(acao='ajuste_juros').one().parcela_id, segunda.id)
        relatorio = self.client.get(f'/financeiro/relatorios?contrato_id={contrato.id}').get_data(as_text=True)
        for texto in ('Desconto', 'Juros', '9.099,90'):
            self.assertIn(texto, relatorio)
        self.assertNotIn('Quitada com desconto', relatorio)

        lista = f'/financeiro/lancamentos?contrato_id={contrato.id}'
        html = self.client.get(lista).get_data(as_text=True)
        self.assertIn('<th>Valor da parcela</th><th>Recebido</th>', html)
        desconto = r'<td>R\$ 3\.000,00\s*<small[^>]*>Desconto R\$ 1\.000,00</small>\s*</td>\s*'
        self.assertRegex(html, desconto + '<td></td>')
        self.assertRegex(html, r'<td>R\$ 3\.099,90\s*<small[^>]*>Juros R\$ 99,90')
        pagamento = self.client.get(f'/financeiro/parcelas/{primeira.id}/lancamento?acao=receber')
        self.assertRegex(pagamento.get_data(as_text=True), r'id="valor" name="valor" value="3000[.,]00"')
        self.post(f'/financeiro/parcelas/{primeira.id}/receber', versao=primeira.versao,
                  valor='3000', data_pagamento=hoje_local().isoformat())
        self.assertRegex(self.client.get(lista).get_data(as_text=True),
                         desconto + r'<td><small class="text-nowrap">R\$ 3\.000,00</small></td>')

    def test_voltar_financeiro_sem_historico(self):
        self.login(2)
        c = self.contrato('comodato_fixo')
        p = c.parcelas[2]
        parcela = f'/financeiro/parcelas/{p.id}'
        contrato = f'/financeiro/contratos/{c.id}'
        pagamento = parcela + '/lancamento?acao=receber'
        edicao = parcela + '/lancamento?acao=editar'
        for rota, retorno in [
            (edicao, pagamento),
            (parcela + '/mes-sem-cobranca', pagamento),
            (contrato + f'/quitar?parcela_id={p.id}', pagamento),
            (contrato + f'/ajustar/desconto?parcela_id={p.id}', pagamento),
            (contrato + f'/ajustar/juros?parcela_id={p.id}', pagamento),
            (contrato + f'/renegociar?parcela_id={p.id}', edicao),
            (pagamento, f'/financeiro/lancamentos?contrato_id={c.id}'),
        ]:
            with self.subTest(rota=rota):
                html = self.client.get(rota).get_data(as_text=True)
                self.assertIn('data-fin-metodo="GET"', html)
                self.assertIn(retorno, re.search(r'<a data-voltar[^>]+href="([^"]+)"', html).group(1))

    def test_fixo_atraso_edicao_inoperante_e_renegociacao(self):
        self.login(2)
        c = ContratoFinanceiro(codigo='FIXO-TESTE', cliente='Teste fixo',
            modalidade='comodato_fixo', quantidade_parcelas=6,
            primeiro_vencimento=date(2026, 10, 31), base_mensal=Decimal('500'),
            valor_total=Decimal('3000'), criado_por=2)
        gerar_parcelas(c)
        db.session.add(c)
        db.session.commit()
        paga, vencida, parada, *outras = c.parcelas
        self.post(f'/financeiro/parcelas/{paga.id}/receber', versao=paga.versao,
                  valor='500', data_pagamento='2026-10-31')
        db.session.expire_all()
        self.assertEqual(situacao(vencida, date(2026, 12, 26)), 'Atrasado')
        self.assertEqual(vencida.vencimento, date(2026, 11, 30))
        base = f'/financeiro/parcelas/{vencida.id}'
        url = f'/financeiro/contratos/{c.id}/renegociar'
        lista = self.client.get(f'/financeiro/lancamentos?contrato_id={c.id}').get_data(as_text=True)
        for acao in ('quitar', 'renegociar'):
            pagina = self.client.get(f'/financeiro/contratos/{c.id}/{acao}?parcela_id={parada.id}').get_data(as_text=True)
            abas = pagina.split('aria-label="Operações da parcela">')[1].split('</nav>')[0]
            self.assertEqual(abas.count('<a '), 6)
            self.assertIn('>Quitar contrato</a>', abas)
            self.assertIn('>Editar parcelas</a>', abas)
            self.assertEqual(abas.count('aria-current="page"'), 1)
            self.assertIn(f'/parcelas/{parada.id}/lancamento?acao=editar', abas)
            self.assertNotIn('nav-pills', pagina)
        self.assertNotIn('Acertar saldo', lista)
        self.assertNotIn(url, lista)
        for acao in ('receber', 'editar'):
            pagina = self.client.get(base + '/lancamento?acao=' + acao).get_data(as_text=True)
            abas = pagina.split('aria-label="Operações da parcela">')[1].split('</nav>')[0]
            self.assertEqual(abas.count('<a '), 6)
            self.assertNotIn(url, abas)
            if acao == 'editar':
                self.assertIn(url, pagina)
                self.assertNotIn('nav-pills', pagina)
                self.assertIn('name="selecionadas"', pagina)
                self.assertNotIn('name="etapa" value="selecionar"', pagina)
                self.assertIn('data-remover-parcela', pagina)
                self.assertNotIn('Remover última parcela', pagina)
                for chave in ('adicionar-parcela', 'salvar-acordo'):
                    self.assertIn(f'id="{chave}"', pagina)
                self.assertIn('name="versoes" value="' + ','.join(
                    f'{item.id}:{item.versao}' for item in c.parcelas[1:]) + '"', pagina)
            self.assertIn(f'/financeiro/contratos/{c.id}/quitar', abas)
        self.assertIn(base + '/lancamento?acao=receber', lista)
        tela = self.client.get(base + '/lancamento?acao=receber').get_data(as_text=True)
        self.assertIn(base + '/lancamento?acao=editar', tela)
        self.assertIn(base + '/mes-sem-cobranca', tela)
        self.post(base + '/apurar', versao=vencida.versao, vencimento='2026-12-28',
                  valor_real='500', observacao='Prazo combinado')
        db.session.expire_all()
        self.assertEqual(vencida.vencimento, date(2026, 12, 28))
        self.assertFalse(vencida.recebimentos)
        self.post(base + '/apurar', versao=vencida.versao, valor_real='400', observacao='Teste de saldo')
        db.session.expire_all()
        self.assertEqual(vencida.valor_real, 500)
        def versoes(parcelas):
            return ','.join(f'{p.id}:{p.versao}' for p in parcelas)
        for mes in ('Dezembro', 'Janeiro'):
            self.post(f'/financeiro/parcelas/{parada.id}/mes-sem-cobranca',
                      versoes=versoes(c.parcelas[2:]), motivo=mes + ' sem geração')
            db.session.expire_all()
        self.assertEqual([p.vencimento.isoformat() for p in c.parcelas],
                         ['2026-10-31', '2026-12-28', '2027-02-28', '2027-03-31', '2027-04-30', '2027-05-31'])
        resposta = self.post(url, versoes=versoes(c.parcelas[1:]),
                             selecionadas=[vencida.id, parada.id], motivo='Acordo de prazo',
                             vencimento=['2027-01-10', '2027-02-10', '2027-03-10'],
                             valor=['300', '300', '400'])
        self.assertEqual(resposta.status_code, 302)
        db.session.expire_all()
        self.assertEqual(len(c.parcelas), 7)
        self.assertEqual(sum(p.valor_real for p in c.parcelas), 3000)
        self.assertEqual(resumo(c.parcelas)['aberto'], 2500)
        self.assertEqual(resumo(c.parcelas)['recebido'], 500)
        self.assertEqual(paga.vencimento, date(2026, 10, 31))
        self.assertEqual(RecebimentoFinanceiro.query.count(), 1)

    def test_mes_sem_cobranca_adia_calendario_sem_criar_parcela(self):
        cliente = ClienteFinanceiro(nome='Cliente com mês sem cobrança', criado_por=1)
        db.session.add(cliente)
        db.session.flush()
        for modalidade in ('comodato_fixo', 'comodato_variavel'):
            with self.subTest(modalidade=modalidade):
                dados = dict(cliente_id=str(cliente.id), modalidade=modalidade,
                             primeiro_vencimento='2025-10-31', base_mensal='500')
                if modalidade == 'comodato_fixo':
                    dados['valor_total'] = '30000'
                else:
                    dados['quantidade_parcelas'] = '60'
                self.post('/financeiro/contratos/novo', **dados)
                contrato = ContratoFinanceiro.query.filter_by(modalidade=modalidade).one()
                parcela = contrato.parcelas[19]
                self.assertEqual(parcela.vencimento, date(2027, 5, 31))
                anterior = contrato.parcelas[18].vencimento
                valores = [(p.numero, p.previsao, p.valor_real) for p in contrato.parcelas]
                versoes = ','.join(f'{p.id}:{p.versao}' for p in contrato.parcelas[19:])
                url = f'/financeiro/parcelas/{parcela.id}/mes-sem-cobranca'
                tela = self.client.get(f'/financeiro/parcelas/{parcela.id}/lancamento?acao=editar')
                self.assertEqual(tela.status_code, 200)
                if modalidade == 'comodato_variavel':
                    self.assertNotIn(url, tela.get_data(as_text=True))
                    self.assertEqual(self.client.get(url).status_code, 404)
                    self.assertEqual(self.post(url, versoes=versoes, motivo='Teste').status_code, 404)
                    db.session.expire_all()
                    self.assertEqual(parcela.vencimento, date(2027, 5, 31))
                    continue
                self.assertIn(url, tela.get_data(as_text=True))
                previa = self.client.get(url).get_data(as_text=True)
                self.assertIn('30/06/2027', previa)
                self.assertIn('31/07/2027', previa)
                self.post(url, versoes=versoes, motivo='')
                db.session.expire_all()
                self.assertEqual(parcela.vencimento, date(2027, 5, 31))
                resposta = self.post(url, versoes=versoes, motivo='Sistema inoperante, sem geração.')
                self.assertIn('contrato_id=', resposta.location)
                db.session.expire_all()
                self.assertEqual(contrato.quantidade_parcelas, 60)
                self.assertEqual([(p.numero, p.previsao, p.valor_real) for p in contrato.parcelas], valores)
                self.assertEqual(contrato.parcelas[18].vencimento, anterior)
                self.assertEqual([p.vencimento for p in contrato.parcelas[19:22]],
                                 [date(2027, 6, 30), date(2027, 7, 31), date(2027, 8, 31)])
                self.post(url, versoes=versoes, motivo='Reenvio da tela antiga.')
                db.session.expire_all()
                self.assertEqual(parcela.vencimento, date(2027, 6, 30))
                html = self.client.get(resposta.location).get_data(as_text=True)
                linhas = re.search(r'<tr class="fin-mes-sem-cobranca">(.*?)</tr>\s*<tr>(.*?)</tr>', html, re.DOTALL)
                self.assertIsNotNone(linhas)
                registro, cobranca = linhas.groups()
                for texto in ('20/60', '31/05/2027', 'Sistema inoperante', 'Sistema inoperante, sem geração.'):
                    self.assertIn(texto, registro)
                self.assertNotIn('R$', registro)
                self.assertNotIn('Registrar pagamento', registro)
                self.assertIn('20/60', cobranca)
                self.assertIn('30/06/2027', cobranca)

                seguinte = contrato.parcelas[20]
                seguinte.recebimentos.append(RecebimentoFinanceiro(
                    valor=Decimal('100'), data_pagamento=hoje_local(), criado_por=1))
                db.session.commit()
                atuais = ','.join(f'{p.id}:{p.versao}' for p in contrato.parcelas[19:])
                bloqueada = self.post(url, versoes=atuais, motivo='Outro mês')
                self.assertEqual(bloqueada.location, url)
                self.assertIn('parcela já paga', self.client.get(url).get_data(as_text=True))
                self.assertEqual(parcela.vencimento, date(2027, 6, 30))

    def test_cancelar_juros_preserva_desconto(self):
        c = self.contrato('venda')
        p = c.parcelas[0]
        base = f'/financeiro/parcelas/{p.id}'
        for tipo, valor in [('desconto', '20'), ('juros', '35')]:
            self.post(f'/financeiro/contratos/{c.id}/ajustar/{tipo}?parcela_id={p.id}',
                      versao=p.versao, valor=valor, motivo='Acordo')
            db.session.expire_all()
        url = base + '/cancelar-juros'
        self.assertIn(url, self.client.get(base + '/lancamento?acao=editar').get_data(as_text=True))
        versao = p.versao
        for v, motivo in [(versao, '  '), (versao - 1, 'Antigo')]:
            self.post(url, versao=v, motivo=motivo)
            db.session.expire_all()
            self.assertEqual(p.valor_real, 1815)
        self.post(url, versao=versao, motivo='Erro na cobrança')
        self.post(url, versao=versao, motivo='Duplicado')
        db.session.expire_all()
        self.assertEqual((p.valor_real, p.juros, p.desconto_concedido), (1780, 0, 20))
        self.assertIn('Erro na cobrança', EventoFinanceiro.query.filter_by(acao='cancelar_juros').one().detalhe)

    def test_acertar_saldo_variavel(self):
        c = self.contrato()
        p, q = c.parcelas[:2]
        base = f'/financeiro/contratos/{c.id}'
        html = self.client.get(f'/financeiro/lancamentos?contrato_id={c.id}').get_data(as_text=True)
        for texto in ('Acertar saldo', base + '/quitar', base + '/renegociar'):
            self.assertNotIn(texto, html)
        self.assertIn('Registrar pagamento', html)
        self.assertNotIn('Reagendar parcelas seguintes', self.client.get(
            f'/financeiro/parcelas/{p.id}/lancamento?acao=receber').get_data(as_text=True))
        self.assertIn('Não há saldo apurado', self.client.get(base + '/quitar').get_data(as_text=True))
        self.assertIn('Salvar vencimentos', self.client.get(base + '/renegociar').get_data(as_text=True))
        def versoes():
            return ','.join(f'{i.id}:{i.versao}' for i in sorted(c.parcelas, key=lambda i: i.vencimento))
        self.post(base + '/renegociar', etapa='datas', versoes=versoes(), motivo='Adiamento',
                  **{f'data_{q.id}': '2031-01-01'})
        db.session.expire_all()
        self.assertEqual(q.vencimento, date(2031, 1, 1))
        self.assertIn('Adiamento', self.client.get(base + '/renegociacoes').get_data(as_text=True))
        p.valor_real = Decimal('125')
        db.session.commit()
        self.post(base + '/quitar', versoes=versoes(), valor='125', data_pagamento=hoje_local().isoformat())
        db.session.expire_all()
        self.assertEqual(p.recebimentos[0].valor, Decimal('125'))
        self.assertFalse(q.recebimentos)
        self.assertIsNone(q.valor_real)

    def test_renegociar_selecao_e_historico(self):
        c = self.contrato()
        a, b, d, pendente = c.parcelas[:4]
        for p in (a, b, d):
            p.valor_real = Decimal('500')
        db.session.add(EventoFinanceiro(parcela_id=b.id, usuario_id=1, acao='renegociacao', detalhe='Ajuste antigo'))
        db.session.commit()
        base = f'/financeiro/contratos/{c.id}'
        lista = f'/financeiro/lancamentos?contrato_id={c.id}'
        url = base + '/renegociar'
        self.assertNotIn(url, self.client.get(lista).get_data(as_text=True))
        def versoes():
            return ','.join(f'{p.id}:{p.versao}' for p in sorted(c.parcelas, key=lambda p: (p.vencimento, p.numero)))
        original = (a.valor_real, a.vencimento, a.versao)
        dados = dict(versoes=versoes(), selecionadas=[b.id, d.id], valor=['250'] * 4,
                     vencimento=[f'2028-0{i}-10' for i in range(1, 5)], motivo='Novo acordo')
        for erro in (dict(motivo=' '), dict(motivo='a' * 501), dict(selecionadas=[b.id, b.id]),
                     dict(selecionadas=[b.id, pendente.id]), dict(selecionadas=[]),
                     dict(valor=['300'] * 4), dict(vencimento=list(reversed(dados['vencimento'])))):
            self.assertEqual(self.post(url, **{**dados, **erro}).status_code, 400)
        self.assertEqual(self.post(url, **dados).status_code, 302)
        db.session.expire_all()
        self.assertEqual((a.valor_real, a.vencimento, a.versao), original)
        self.assertIsNone(pendente.valor_real)
        self.assertEqual((c.codigo, c.quantidade_parcelas), ('TESTE', 50))
        self.assertEqual(resumo(c.parcelas)['aberto'], 1500)
        self.assertEqual(self.post(url, **dados).status_code, 400)
        self.assertIn('1 acordo', self.client.get(lista).get_data(as_text=True))
        # Ao incorporar b em a, o primeiro acordo permanece consultável.
        self.assertEqual(self.post(url, versoes=versoes(), selecionadas=[a.id, b.id],
            removidas=[b.id], valor=['750'], vencimento=['2027-01-10'], motivo='Unificar parcelas').status_code, 302)
        db.session.expire_all()
        self.assertEqual(c.quantidade_parcelas, 49)
        self.assertIn('2 acordos', self.client.get(lista).get_data(as_text=True))
        historico = self.client.get(base + '/renegociacoes').get_data(as_text=True)
        for texto in ('Novo acordo', 'Unificar parcelas', 'Ajuste antigo', '48 → 50', '50 → 49',
                      'R$ 500,00', 'R$ 250,00', '10/04/2028'):
            self.assertIn(texto, historico)

    def test_renegociar_proxima_parcela_por_vencimento(self):
        c = self.contrato('venda')
        primeira, segunda, terceira = c.parcelas[:3]
        primeira.vencimento = date(2024, 3, 10)
        db.session.commit()
        base = f'/financeiro/parcelas/{segunda.id}'
        html = self.client.get(base + '/lancamento?acao=receber').get_data(as_text=True)
        self.assertIn(f'name="parcela_saldo" value="{primeira.id}"', html)
        self.post(base + '/receber', versao=segunda.versao, valor='900', destino_saldo='seguinte',
                  motivo_diferenca='Metade', data_pagamento=hoje_local().isoformat(),
                  parcela_saldo=primeira.id, **{f'versao_{primeira.id}': primeira.versao})
        db.session.expire_all()
        self.assertEqual((primeira.valor_real, terceira.valor_real), (2700, 1800))

    def test_remover_parcela_especifica_sem_deslocar_as_outras(self):
        c = self.contrato('comodato_fixo')
        paga, a, b, d, e = c.parcelas[:5]
        paga.recebimentos.append(RecebimentoFinanceiro(valor=paga.valor_real,
            data_pagamento=paga.vencimento, criado_por=1))
        db.session.commit()
        url = f'/financeiro/contratos/{c.id}/renegociar'
        ids = [a.id, b.id, d.id, e.id]
        dados = dict(versoes=','.join(f'{p.id}:{p.versao}' for p in c.parcelas[1:]),
                     selecionadas=ids, removidas=[a.id, d.id], motivo='Redistribuição',
                     valor=['3600', '3600'], vencimento=[b.vencimento.isoformat(), e.vencimento.isoformat()])
        for invalido in (dict(motivo=' '), dict(removidas=[paga.id]), dict(removidas=[]),
                         dict(removidas=[d.id,d.id]), dict(removidas=ids), dict(valor=['1','2'])):
            self.assertEqual(self.post(url, **{**dados, **invalido}).status_code, 400)
        self.assertEqual(self.post(url, **dados).status_code, 302)
        db.session.expire_all()
        self.assertEqual([p.id for p in c.parcelas[:3]], [paga.id, ids[1], ids[3]])
        self.assertEqual([p.numero for p in c.parcelas[:3]], [1,3,5])
        self.assertEqual(len(c.parcelas), 46)
        self.assertEqual(resumo(c.parcelas)['aberto'], 47 * 1800)
        self.assertEqual(resumo(c.parcelas)['recebido'], 1800)

    def test_renegociar_remove_ultimo_vencimento_apos_adiamento(self):
        c = ContratoFinanceiro(codigo='ADIAR', cliente='Cliente teste', modalidade='venda',
            quantidade_parcelas=3, primeiro_vencimento=date(2027, 1, 10),
            base_mensal=Decimal('500'), criado_por=1)
        gerar_parcelas(c)
        c.parcelas[0].vencimento = date(2029, 1, 10)
        db.session.add(c)
        db.session.commit()
        url = f'/financeiro/contratos/{c.id}/renegociar'
        html = self.client.get(url).get_data(as_text=True)
        self.assertLess(html.index('2027-02-10'), html.index('2027-03-10'))
        self.assertLess(html.index('2027-03-10'), html.index('2029-01-10'))
        primeira, segunda, terceira = c.parcelas
        versoes = ','.join(f'{p.id}:{p.versao}' for p in (segunda, terceira, primeira))
        resposta = self.post(url, versoes=versoes, selecionadas=[p.id for p in c.parcelas],
                             removidas=[primeira.id], motivo='Consolidar o saldo', valor=['500', '1000'],
                             vencimento=['2027-02-10', '2027-03-10'])
        self.assertEqual(resposta.status_code, 302)
        self.assertEqual([p.numero for p in c.parcelas], [2, 3])

    def test_renegociar_parcelas_em_aberto_sem_recebimento(self):
        c = ContratoFinanceiro(codigo='RENEG', cliente='Cliente teste', modalidade='venda',
            quantidade_parcelas=4, primeiro_vencimento=date(2025, 1, 10),
            base_mensal=Decimal('1000'), criado_por=1)
        gerar_parcelas(c)
        db.session.add(c)
        db.session.commit()
        paga = c.parcelas[0]
        self.post(f'/financeiro/parcelas/{paga.id}/receber', versao=paga.versao,
                  valor='1000', data_pagamento='2025-01-10')
        url = f'/financeiro/contratos/{c.id}/renegociar'
        self.assertIn('Selecionar todas', self.client.get(url).get_data(as_text=True))
        versoes = ','.join(f'{p.id}:{p.versao}' for p in c.parcelas[1:])
        selecao = dict(versoes=versoes, selecionadas=[p.id for p in c.parcelas[1:]], motivo='Novo prazo')
        tela = self.post(url, etapa='selecionar', **selecao)
        self.assertIn('Adicionar parcela', tela.get_data(as_text=True))
        datas = ['2027-01-10', '2027-02-10', '2027-03-10', '2027-04-10']
        invalida = self.post(url, **selecao, valor=['700'] * 4, vencimento=datas)
        self.assertEqual(invalida.status_code, 400)
        self.assertEqual(c.quantidade_parcelas, 4)
        valores = ['750'] * 4
        self.assertEqual(self.post(url, **selecao, valor=valores, vencimento=datas).status_code, 302)
        self.assertEqual(c.quantidade_parcelas, 5)
        self.assertEqual([p.valor_real for p in c.parcelas[1:]], [Decimal('750')] * 4)
        self.assertEqual([p.vencimento.isoformat() for p in c.parcelas[1:]], datas)
        self.assertEqual(paga.vencimento, date(2025, 1, 10))
        self.assertEqual(RecebimentoFinanceiro.query.count(), 1)
        self.assertEqual(EventoFinanceiro.query.filter_by(acao='parcela_renegociada').count(), 4)
        self.assertEqual(self.post(url, **selecao, valor=valores, vencimento=datas).status_code, 400)
        for quantidade in (2, 1):
            versoes = ','.join(f'{p.id}:{p.versao}' for p in c.parcelas if not p.recebimentos)
            resposta = self.post(url, versoes=versoes, valor=[str(3000 // quantidade)] * quantidade,
                                 selecionadas=[p.id for p in c.parcelas if not p.recebimentos], motivo='Consolidar',
                                 removidas=[p.id for p in c.parcelas if not p.recebimentos][quantidade:],
                                 vencimento=datas[:quantidade])
            self.assertEqual(resposta.status_code, 302)
            self.assertEqual(c.quantidade_parcelas, quantidade + 1)
            self.assertEqual(len(c.parcelas), quantidade + 1)
            self.assertEqual(resumo(c.parcelas)['aberto'], Decimal('3000'))
            self.assertEqual(RecebimentoFinanceiro.query.count(), 1)
        relatorio = self.client.get(f'/financeiro/relatorios?contrato_id={c.id}').get_data(as_text=True)
        self.assertEqual(relatorio.count('<td class="report-installment">'), 2)

    def test_comodato_181_parcelas_aguardam_leitura(self):
        c=ContratoFinanceiro(codigo='BELA-TESTE',cliente='Cliente Exemplo',
            modalidade='comodato_variavel',quantidade_parcelas=181,
            primeiro_vencimento=date(2025,4,10),base_mensal=Decimal('2737.00'),criado_por=1)
        gerar_parcelas(c)
        self.assertEqual(len(c.parcelas),181)
        self.assertTrue(all(p.previsao==Decimal('1915.90') for p in c.parcelas[:36]))
        self.assertTrue(all(p.previsao==Decimal('1368.50') for p in c.parcelas[36:]))
        self.assertEqual(c.parcelas[36].vencimento,date(2028,4,10))
        self.assertEqual(c.parcelas[37].vencimento,date(2028,5,10))
        self.assertTrue(all(p.valor_real is None and not p.recebimentos for p in c.parcelas))

    def test_apuracao_recebimento_integral_and_audit(self):
        p=self.contrato().parcelas[0];pid=p.id
        self.post(f'/financeiro/parcelas/{pid}/receber',versao=p.versao,valor='655,31',data_pagamento='2024-01-10')
        self.assertEqual(RecebimentoFinanceiro.query.count(),0)
        self.post(f'/financeiro/parcelas/{pid}/apurar',versao=p.versao,valor_real='655,31',nota_kit='1278')
        self.assertEqual(p.valor_real,Decimal('655.31'));self.assertEqual(p.previsao,Decimal('1260'))
        for valor in ('600', '0'):
            self.post(f'/financeiro/parcelas/{pid}/receber',versao=p.versao,valor=valor,data_pagamento='2024-01-10')
        self.assertEqual(RecebimentoFinanceiro.query.count(),0)
        self.post(f'/financeiro/parcelas/{pid}/receber',versao=p.versao,valor='655,31',data_pagamento='2024-01-10')
        self.assertEqual(RecebimentoFinanceiro.query.count(),1);self.assertEqual(situacao(p),'Pago')
        self.post(f'/financeiro/parcelas/{pid}/receber',versao=p.versao,valor='655,31',data_pagamento='2024-01-10')
        self.post(f'/financeiro/parcelas/{pid}/apurar',versao=p.versao,valor_real='10',observacao='alteração')
        self.assertEqual(RecebimentoFinanceiro.query.count(),1);self.assertEqual(p.valor_real,Decimal('655.31'))
        self.assertEqual(EventoFinanceiro.query.count(),2)

    def test_editar_data_pagamento_atualiza_atraso_com_historico(self):
        parcela = self.contrato(modalidade='venda').parcelas[0]
        vencimento = parcela.vencimento
        data_atrasada = vencimento + timedelta(days=3)
        self.post(f'/financeiro/parcelas/{parcela.id}/receber', versao=parcela.versao,
                  valor='1800', data_pagamento=data_atrasada.isoformat())
        detalhe = f'/financeiro/parcelas/{parcela.id}/lancamento'
        self.assertIn('Pago em atraso (3 dias)', self.client.get(detalhe).get_data(as_text=True))
        url = f'/financeiro/parcelas/{parcela.id}/data-pagamento'
        versao = parcela.versao
        self.post(url, versao=versao, data_pagamento=vencimento.isoformat())
        self.assertEqual(parcela.recebimentos[0].data_pagamento, vencimento)
        self.assertEqual(parcela.recebimentos[0].valor, Decimal('1800'))
        self.assertNotIn('Pago em atraso', self.client.get(detalhe).get_data(as_text=True))
        self.assertTrue(EventoFinanceiro.query.filter_by(parcela_id=parcela.id, acao='data_pagamento').first())
        self.post(url, versao=versao, data_pagamento=data_atrasada.isoformat())
        self.assertEqual(parcela.recebimentos[0].data_pagamento, vencimento)

    def test_pagamento_parcial_soma_diferenca_na_parcela_seguinte(self):
        contrato = self.contrato(modalidade='venda')
        parcela, seguinte = contrato.parcelas[:2]
        vencimento = seguinte.vencimento
        url = f'/financeiro/parcelas/{parcela.id}/receber'
        pagamento = dict(versao=parcela.versao, valor='1.500,00',
                         data_pagamento=hoje_local().isoformat(), destino_saldo='seguinte',
                         parcela_saldo=seguinte.id, motivo_diferenca='Diferença acordada')
        self.post(url, **pagamento, **{f'versao_{seguinte.id}': seguinte.versao + 1})
        self.assertFalse(parcela.recebimentos)
        self.assertEqual(seguinte.valor_real, Decimal('1800'))
        self.post(url, **pagamento, **{f'versao_{seguinte.id}': seguinte.versao})
        self.assertEqual(parcela.recebimentos[0].valor, Decimal('1500'))
        self.assertEqual(seguinte.valor_real, Decimal('2100'))
        self.assertEqual(seguinte.vencimento, vencimento)
        self.assertEqual(len(contrato.parcelas), 48)
        self.assertEqual(resumo(contrato.parcelas)['aberto'], Decimal('84900'))

    def test_encerrar_parcela_com_recebimento_diferente_do_valor(self):
        for valor, opcao, registrado in (
            ('1.831,16', 'transferir', Decimal('1831.16')),
            ('1.787,57', 'encerrar', Decimal('1787.57')),
        ):
            with self.subTest(valor=valor):
                contrato = self.contrato(modalidade='venda', codigo=valor)
                parcela = contrato.parcelas[0]
                url = f'/financeiro/parcelas/{parcela.id}/receber'
                pagamento = dict(versao=parcela.versao, valor=valor, data_pagamento=hoje_local().isoformat(),
                                 destino_saldo=opcao)
                self.post(url, **pagamento)
                self.assertFalse(parcela.recebimentos)
                motivo = 'Diferença confirmada com o cliente'
                self.post(url, motivo_diferenca=motivo, **pagamento)
                self.assertEqual(parcela.valor_real, Decimal('1800.00'))
                self.assertEqual(parcela.recebimentos[0].valor, registrado)
                self.assertEqual(situacao(parcela), 'Pago')
                self.assertEqual(len(contrato.parcelas), 48)
                evento = EventoFinanceiro.query.filter_by(
                    parcela_id=parcela.id, acao='diferenca_recebimento').one()
                self.assertIn(motivo, evento.detalhe)

    def test_apuracao_igual_nao_duplica_historico(self):
        p=self.contrato().parcelas[0]
        self.post(f'/financeiro/parcelas/{p.id}/apurar',versao=p.versao,valor_real='1181',nota_kit='1528')
        versao=p.versao
        for motivo in ['', 'ND']:
            self.post(f'/financeiro/parcelas/{p.id}/apurar',versao=p.versao,
                valor_real='1181',nota_kit='1528',observacao=motivo)
        self.assertEqual(EventoFinanceiro.query.count(),1)
        self.assertEqual(p.versao,versao)
        self.assertIsNone(p.observacao)

    def test_avisos_vencimento_nas_telas(self):
        p=self.contrato().parcelas[0]
        p.valor_real=Decimal('100')
        rotas=[f'/financeiro/contratos/{p.contrato_id}', '/financeiro/consultas',
               f'/financeiro/lancamentos?contrato_id={p.contrato_id}', f'/financeiro/parcelas/{p.id}/lancamento']
        for dias,texto,classe in [(5,'Vence em 5 dias','fin-upcoming'),
                                  (1,'Vence em 1 dia','fin-upcoming'),
                                  (0,'Vence hoje','fin-today'),
                                  (-3,'Atrasada há 3 dias','fin-overdue')]:
            p.vencimento=hoje_local()+timedelta(days=dias);db.session.commit()
            for rota in rotas:
                resposta=self.client.get(rota)
                self.assertEqual(resposta.status_code,200)
                self.assertIn(texto,resposta.get_data(as_text=True))
                self.assertIn(classe,resposta.get_data(as_text=True))
        p.valor_real=None;db.session.commit()
        html=self.client.get(rotas[-1]).get_data(as_text=True)
        self.assertIn('Aguardando medição',html)
        self.assertIn('Vencimento há 3 dias',html)
        self.post(f'/financeiro/parcelas/{p.id}/apurar',versao=p.versao,valor_real='100')
        self.post(f'/financeiro/parcelas/{p.id}/receber',versao=p.versao,valor='100',data_pagamento=hoje_local().isoformat())
        html=self.client.get(rotas[-1]).get_data(as_text=True)
        self.assertIn('fin-paid',html)
        self.assertNotIn('Atrasada há',html)

    def test_status_zero_today_and_pending(self):
        p=self.contrato().parcelas[0];p.vencimento=hoje_local()
        self.assertEqual(situacao(p),'Aguardando apuração')
        p.valor_real=Decimal('0');self.assertEqual(situacao(p),'Vence hoje')
        p.vencimento-=timedelta(days=1);self.assertEqual(situacao(p),'Atrasado')
        db.session.commit()
        self.post(f'/financeiro/parcelas/{p.id}/receber',versao=p.versao,valor='0',data_pagamento=hoje_local().isoformat())
        self.assertEqual(situacao(p),'Pago')

    def test_access_csrf_and_feature_flag(self):
        c=self.contrato()
        self.login(2)
        for path in ['/financeiro/','/financeiro/contratos/novo',f'/financeiro/contratos/{c.id}','/financeiro/relatorios','/financeiro/relatorios/exportar']:
            self.assertEqual(self.client.get(path).status_code,200,path)
        self.assertEqual(self.client.get('/estoque/saldo').status_code,403)
        self.assertEqual(self.client.get('/').location,'/financeiro/')
        html=self.client.get('/financeiro/').get_data(as_text=True)
        self.assertIn('Gestão de Estoque',html)
        self.assertEqual(html.count('aria-disabled="true"'),9)
        self.assertNotIn('href="/estoque/saldo"',html)
        self.assertEqual(self.client.post('/financeiro/contratos/novo',data={}).status_code,400)
        self.login(3);self.assertEqual(self.client.get('/financeiro/').status_code,403)
        self.assertEqual(self.client.get('/financeiro/relatorios/exportar').status_code,403)
        self.login(4);self.assertEqual(self.client.get('/financeiro/').status_code,200)
        self.app.config['FINANCEIRO_HABILITADO']=False
        self.assertEqual(self.client.get('/financeiro/').status_code,404)

    def test_filters_receipt_date_csv_and_pages(self):
        c=self.contrato('venda');p=c.parcelas[0]
        self.post(f'/financeiro/parcelas/{p.id}/receber',versao=p.versao,valor='1800',data_pagamento='2025-02-05')
        for path in ['/financeiro/','/financeiro/contratos/novo',f'/financeiro/contratos/{c.id}','/financeiro/relatorios']:
            self.assertEqual(self.client.get(path).status_code,200,path)
        base='/financeiro/relatorios/exportar?'
        text=self.client.get(base+'tipo=recebimentos&inicio=2025-02-01&fim=2025-02-28').data.decode('utf-8-sig')
        self.assertIn('1800,00',text);self.assertIn('05/02/2025',text)
        text=self.client.get(base+'tipo=cobrancas&inicio=2025-02-01&fim=2025-02-28').data.decode('utf-8-sig')
        self.assertNotIn('05/02/2025',text)
        text=self.client.get(base+'tipo=recebimentos&inicio=2026-01-01').data.decode('utf-8-sig')
        self.assertNotIn('Bucar Engenharia',text)
        self.assertEqual(self.client.get(base+'inicio=2026-12-01&fim=2026-01-01').status_code,400)

    def test_create_optional_total_duplicate_and_invalid_money(self):
        self.post('/financeiro/clientes/novo',nome='Cliente',ativo='1')
        cliente=ClienteFinanceiro.query.one()
        data=dict(codigo='NOVO',cliente_id=str(cliente.id),modalidade='venda',quantidade_parcelas='3',
                  primeiro_vencimento='2026-12-31',base_mensal='1.000,00',valor_total='3.000,00')
        self.assertEqual(self.post('/financeiro/contratos/novo',**data).status_code,302)
        c=ContratoFinanceiro.query.one();self.assertEqual(c.valor_total,Decimal('3000'))
        self.assertEqual(len(c.parcelas),3)
        self.post('/financeiro/contratos/novo',**data)
        self.assertEqual(ContratoFinanceiro.query.count(),1)
        for valor in ['NaN','Infinity','-1','1.234','1000000000000']:
            with self.assertRaises(ValueError):dinheiro(valor)
        self.assertEqual(dinheiro('0'),Decimal('0'))

    def test_stale_edit_and_future_payment(self):
        p=self.contrato('venda').parcelas[0]
        self.post(f'/financeiro/parcelas/{p.id}/apurar',versao=0,valor_real='1',observacao='teste')
        self.assertEqual(p.valor_real,Decimal('1800'))
        self.post(f'/financeiro/parcelas/{p.id}/receber',versao=p.versao,valor='1800',data_pagamento=(hoje_local()+timedelta(days=1)).isoformat())
        self.assertEqual(RecebimentoFinanceiro.query.count(),0)

    def test_client_registration_contract_and_receivables_flow(self):
        self.login(2)
        self.post('/financeiro/clientes/novo',nome='Cliente Financeiro',documento='123.456.789-01',
            telefone='11999990000',email='cliente@example.com',ativo='1')
        cadastro=ClienteFinanceiro.query.one()
        self.assertEqual(cadastro.documento,'12345678901')
        self.assertEqual(cadastro.criado_por,2)
        data=dict(codigo='CAD-001',cliente_id=str(cadastro.id),modalidade='venda',quantidade_parcelas='2',
            primeiro_vencimento='2026-01-10',base_mensal='100',valor_total='200')
        self.post('/financeiro/contratos/novo',**data)
        c=ContratoFinanceiro.query.one()
        self.assertEqual(c.cliente_id,cadastro.id)
        self.assertEqual(c.criado_por,2)
        p=c.parcelas[0]
        self.post(f'/financeiro/parcelas/{p.id}/receber',versao=p.versao,valor='100',data_pagamento='2026-01-10',destino='lancamento')
        base=f'/financeiro/relatorios/exportar?tipo=a_receber&cliente_id={cadastro.id}'
        text=self.client.get(base).data.decode('utf-8-sig')
        self.assertEqual(len(text.strip().splitlines()),2)
        self.assertIn('10/02/2026',text)
        self.assertNotIn('10/01/2026',text)
        other=ClienteFinanceiro(nome='Outro cliente',ativo=True,criado_por=2)
        db.session.add(other);db.session.commit()
        text=self.client.get(f'/financeiro/relatorios/exportar?cliente_id={other.id}').data.decode('utf-8-sig')
        self.assertEqual(len(text.strip().splitlines()),1)
        self.post('/financeiro/contratos/novo', **dict(data, codigo='OUTRO-RELATORIO', cliente_id=str(other.id)))
        self.assertIsNotNone(ContratoFinanceiro.query.filter_by(codigo='OUTRO-RELATORIO').first())
        pdf_url = f'/financeiro/relatorios?cliente_id={cadastro.id}&visao=detalhado&imprimir=1'
        ficha = self.client.get(f'/financeiro/clientes/{cadastro.id}').get_data(as_text=True)
        self.assertNotIn(pdf_url.replace('&', '&amp;'), ficha)
        relatorio = self.client.get(pdf_url).get_data(as_text=True)
        self.assertIn('<h1>Cliente Financeiro</h1>', relatorio)
        self.assertIn('/static/img/start_logo.png', relatorio)
        self.assertIn('Contrato CAD-001', relatorio)
        self.assertIn('<th>Parcela</th><th>Valor da parcela</th><th>Recebido</th>', relatorio)
        self.assertNotIn('<th>Valor previsto</th>', relatorio)
        self.assertNotIn('<th>Modelo de negócio</th>', relatorio)
        self.assertNotIn('Contrato OUTRO-RELATORIO', relatorio)
        por_nome = self.client.get('/financeiro/relatorios', query_string={
            'quadro': 'venda_sistema', 'visao': 'detalhado', 'busca': cadastro.nome,
        }).get_data(as_text=True)
        self.assertIn(f'<input type="hidden" name="cliente_id" value="{cadastro.id}">', por_nome)
        self.assertNotIn('Todos os clientes', por_nome)
        self.assertNotIn('OUTRO-RELATORIO', por_nome)
        html = self.client.get(f'/financeiro/lancamentos?cliente_id={cadastro.id}').get_data(as_text=True)
        filtro = re.search(r'<select[^>]+id="modalidade".*?</select>', html, re.S).group()
        self.assertIn('value="venda"', filtro)
        self.assertNotIn('value="comodato_variavel"', filtro)
        for path in ['/financeiro/clientes','/financeiro/clientes/novo',f'/financeiro/clientes/{cadastro.id}',
            f'/financeiro/clientes/{cadastro.id}/editar',f'/financeiro/lancamentos?cliente_id={cadastro.id}',
            f'/financeiro/parcelas/{p.id}/lancamento','/financeiro/relatorios?tipo=a_receber']:
            response=self.client.get(path)
            self.assertEqual(response.status_code,200,path)
            self.assertIn('Usuário logado',response.get_data(as_text=True))
        html=self.client.get(f'/financeiro/parcelas/{p.id}/lancamento').get_data(as_text=True)
        self.assertIn('Registrado por',html)
        self.assertIn('financeiro',html)

    def test_client_edit_inactivate_duplicate_document_and_permissions(self):
        self.post('/financeiro/clientes/novo',nome='Cliente Um',documento='12345678901',ativo='1')
        cadastro=ClienteFinanceiro.query.one()
        self.post('/financeiro/clientes/novo',nome='Cliente Dois',documento='12345678901',ativo='1')
        self.assertEqual(ClienteFinanceiro.query.count(),1)
        self.post(f'/financeiro/clientes/{cadastro.id}/editar',nome='Cliente Alterado',documento='12345678901')
        self.assertEqual(cadastro.nome,'Cliente Alterado')
        self.assertFalse(cadastro.ativo)
        self.post('/financeiro/contratos/novo',codigo='INATIVO',cliente_id=str(cadastro.id),modalidade='venda',
            quantidade_parcelas='2',primeiro_vencimento='2026-01-10',base_mensal='100')
        self.assertEqual(ContratoFinanceiro.query.count(),0)
        self.login(3)
        self.assertEqual(self.client.get('/financeiro/clientes').status_code,403)
        self.assertEqual(self.post('/financeiro/clientes/novo',nome='Proibido',ativo='1').status_code,403)
        self.assertEqual(ClienteFinanceiro.query.count(),1)
        self.login(2)
        self.app.config['FINANCEIRO_PERMISSOES']={'financeiro':{'consultar','relatorios'}}
        self.assertEqual(self.client.get('/financeiro/clientes').status_code,200)
        self.assertEqual(self.client.get('/financeiro/clientes/novo').status_code,403)

    def test_receivables_exclude_unapplied_estimates(self):
        c=self.contrato()
        p=c.parcelas[0]
        self.post(f'/financeiro/parcelas/{p.id}/apurar',versao=p.versao,valor_real='655,31',destino='lancamento')
        text=self.client.get('/financeiro/relatorios/exportar?tipo=a_receber').data.decode('utf-8-sig')
        self.assertEqual(len(text.strip().splitlines()),2)
        self.assertIn('655,31',text)
        self.assertNotIn('Aguardando apuração',text)

    def test_continue_from_new_client_with_spreadsheet_fields(self):
        response=self.post('/financeiro/clientes/novo',nome='Novo cliente mensal',ativo='1',proximo='contrato')
        cadastro=ClienteFinanceiro.query.one()
        self.assertIn(f'/financeiro/contratos/novo?cliente_id={cadastro.id}',response.location)
        data=dict(cliente_id=str(cadastro.id),modalidade='manutencao_sfv',quantidade_parcelas='3',
            primeiro_vencimento='2026-12-10',base_mensal='250,50',fornecedor='Fornecedor novo',
            forma_pagamento='Parcelado',nota_kit='NF-123',observacao='Serviço mensal')
        response=self.post('/financeiro/contratos/novo',**data)
        self.assertEqual(response.status_code,302)
        c=ContratoFinanceiro.query.one()
        self.assertTrue(c.codigo.startswith('CTR-'))
        self.assertEqual(c.fornecedor,'Fornecedor novo')
        self.assertEqual(c.forma_pagamento,'Parcelado')
        self.assertEqual(c.parcelas[0].nota_kit,'NF-123')
        self.assertEqual(c.parcelas[0].valor_real,Decimal('250.50'))
        escolha = self.client.get(f'/financeiro/contratos/novo?cliente_id={cadastro.id}').get_data(as_text=True)
        self.assertNotIn('id="novo-lancamento"', escolha)
        for modelo in ('venda', 'venda_avulsa', 'manutencao', 'comodato_fixo', 'comodato_variavel'):
            self.assertIn(f'modalidade={modelo}&amp;cliente_id={cadastro.id}', escolha)
        html=self.client.get('/financeiro/contratos/novo', query_string={
            'modalidade': 'manutencao', 'cliente_id': cadastro.id,
        }).get_data(as_text=True)
        self.assertIn('name="modalidade" value="manutencao"', html)
        self.assertIn(f'value="{cadastro.id}" selected', html)
        self.assertIn('Fornecedor novo',html)
        self.assertIn('Comodato variável',html)
        self.assertIn('Comodato fixo',html)
        self.assertIn('>NF</label>',html)
        for filtros in ({}, {'busca': '   '}, {'fornecedor': 'fornecedor novo'}):
            inicial = self.client.get('/financeiro/lancamentos', query_string=filtros).get_data(as_text=True)
            self.assertIn('>Cliente, contrato ou NF</label>', inicial)
            self.assertIn('<h1>Contratos e pagamentos</h1>', inicial)
            self.assertNotIn(c.codigo, inicial)
        filtrado = self.client.get('/financeiro/lancamentos', query_string={
            'busca': 'Novo cliente mensal', 'fornecedor': 'fornecedor novo',
        }).get_data(as_text=True)
        self.assertIn(c.codigo, filtrado)
        self.assertIn(f'href="/financeiro/lancamentos?contrato_id={c.id}"', filtrado)
        contrato_html = self.client.get(f'/financeiro/lancamentos?contrato_id={c.id}').get_data(as_text=True)
        self.assertIn('<dt>NF</dt><dd>123</dd>', contrato_html)
        manutencao = self.client.get('/financeiro/lancamentos', query_string={
            'cliente_id': cadastro.id, 'modalidade': 'manutencao',
        }).get_data(as_text=True)
        self.assertIn(c.codigo, manutencao)
        self.assertNotIn('value="manutencao_sfv"', manutencao)
        detalhe = self.client.get(f'/financeiro/parcelas/{c.parcelas[0].id}/lancamento').get_data(as_text=True)
        self.assertIn('NF 123', detalhe)
        self.assertNotIn('Nota do kit', detalhe)
        vazio = self.client.get('/financeiro/lancamentos', query_string={
            'busca': 'Novo cliente mensal', 'fornecedor': 'Fornecedor inexistente',
        }).get_data(as_text=True)
        self.assertIn('Nenhuma parcela encontrada.', vazio)
        self.assertNotIn(c.codigo, vazio)

    def test_change_installment_data_preserves_values_and_audits(self):
        c=self.contrato()
        p=c.parcelas[0]
        original=c.parcelas[1].vencimento
        data=dict(versao=p.versao,vencimento='2026-12-15',nota_kit='NF-999',
            observacao='Leitura pendente',motivo='Ajuste acordado com cliente')
        response=self.post(f'/financeiro/parcelas/{p.id}/dados',**data)
        self.assertIn('/lancamento',response.location)
        self.assertEqual(p.vencimento,date(2026,12,15))
        self.assertEqual(p.nota_kit,'NF-999')
        self.assertEqual(p.previsao,Decimal('1260'))
        self.assertIsNone(p.valor_real)
        self.assertEqual(c.parcelas[1].vencimento,original)
        self.assertEqual(EventoFinanceiro.query.one().acao,'dados_parcela')
        self.post(f'/financeiro/parcelas/{p.id}/dados',**{**data,'vencimento':'2027-01-01'})
        self.assertEqual(p.vencimento,date(2026,12,15))
        self.assertEqual(EventoFinanceiro.query.count(),1)
        self.post(f'/financeiro/parcelas/{p.id}/apurar',versao=p.versao,valor_real='100')
        self.post(f'/financeiro/parcelas/{p.id}/receber',versao=p.versao,valor='100',data_pagamento=hoje_local().isoformat())
        self.post(f'/financeiro/parcelas/{p.id}/dados',**{**data,'versao':p.versao,'vencimento':'2027-01-01'})
        self.assertEqual(p.vencimento,date(2026,12,15))

    def test_reports_unify_exports(self):
        self.login(2)
        response = self.client.get('/financeiro/exportacoes')
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.location.endswith('/financeiro/relatorios'))
        html = self.client.get('/financeiro/relatorios?tipo=cobrancas&situacao=Pago').get_data(as_text=True)
        self.assertIn('Baixar Excel', html)
        self.assertIn('Baixar CSV', html)
        self.assertIn('formato=xlsx', html)
        self.assertIn('situacao=Pago', html)
        self.assertNotIn('name="conjunto"', html)
        cadastro = self.client.get('/financeiro/clientes').get_data(as_text=True)
        self.assertIn('Exportar relação de clientes', cadastro)
        self.assertNotIn('name="conjunto"', cadastro)
        self.assertIn('action="/financeiro/exportacoes/cadastros"', cadastro)
        self.assertNotIn('href="/financeiro/exportacoes"', html)

    def test_organized_sections_and_auxiliary_registrations(self):
        self.login(2)
        for path in ['/financeiro/','/financeiro/cadastros','/financeiro/contratos','/financeiro/registros/novo',
            '/financeiro/consultas','/financeiro/relatorios','/financeiro/cadastros/fornecedores',
            '/financeiro/cadastros/formas_pagamento']:
            self.assertEqual(self.client.get(path).status_code,200,path)
        self.post('/financeiro/cadastros/fornecedores',nome='Fornecedor Equipe')
        item=CadastroFinanceiro.query.one()
        self.assertEqual(item.criado_por,2)
        html=self.client.get('/financeiro/contratos/novo?modalidade=venda').get_data(as_text=True)
        self.assertIn('value="Fornecedor Equipe"',html)
        self.post('/financeiro/cadastros/fornecedores',nome='fornecedor equipe')
        self.assertEqual(CadastroFinanceiro.query.count(),1)
        self.post(f'/financeiro/cadastros/fornecedores/{item.id}/editar')
        self.assertFalse(item.ativo)
        html=self.client.get('/financeiro/contratos/novo?modalidade=venda').get_data(as_text=True)
        self.assertNotIn('value="Fornecedor Equipe"',html)
        self.assertEqual(self.client.get('/financeiro/cadastros/inexistente').status_code,404)
        self.login(3)
        self.assertEqual(self.client.get('/financeiro/exportacoes').status_code,403)
        self.assertEqual(self.post('/financeiro/cadastros/fornecedores',nome='Proibido').status_code,403)

    def test_editar_e_excluir_os_tres_cadastros(self):
        resposta = self.post('/financeiro/clientes/novo', nome='Cliente editável', ativo='1')
        self.assertEqual(resposta.location, '/financeiro/clientes')
        cliente = ClienteFinanceiro.query.one()
        endereco = f'/financeiro/clientes/{cliente.id}'
        lista = self.client.get('/financeiro/clientes').get_data(as_text=True)
        self.assertIn(endereco + '/excluir', lista)
        self.assertNotIn('Abrir cliente', lista)
        resposta = self.post(endereco + '/editar', nome='Cliente atualizado', ativo='1')
        self.assertEqual(resposta.location, '/financeiro/clientes')
        self.assertEqual(cliente.nome, 'Cliente atualizado')
        contrato = self.contrato(modalidade='venda')
        contrato.cliente_id = cliente.id
        contrato.fornecedor = 'Fornecedor usado'
        db.session.commit()
        self.post(endereco + '/excluir')
        self.assertEqual(ClienteFinanceiro.query.count(), 1)
        for tipo in ('fornecedores', 'formas_pagamento'):
            raiz = '/financeiro/cadastros/' + tipo
            self.post(raiz, nome='Opção de teste')
            cadastro = CadastroFinanceiro.query.filter_by(tipo=tipo, nome='Opção de teste').one()
            item = f'{raiz}/{cadastro.id}'
            self.assertEqual(self.client.get(item + '/editar').status_code, 200)
            self.post(item + '/editar', nome='Opção revista', ativo='1')
            self.assertEqual(cadastro.nome, 'Opção revista')
            self.post(item + '/excluir')
            self.assertIsNone(CadastroFinanceiro.query.filter_by(tipo=tipo, nome='Opção revista').first())
        raiz = '/financeiro/cadastros/fornecedores'
        self.post(raiz, nome='Fornecedor usado')
        fornecedor = CadastroFinanceiro.query.filter_by(nome='Fornecedor usado').one()
        self.post(f'{raiz}/{fornecedor.id}/excluir')
        self.assertFalse(fornecedor.ativo)
        self.post(f'{raiz}/{fornecedor.id}/editar', nome='Fornecedor corrigido', ativo='1')
        self.assertEqual(contrato.fornecedor, 'Fornecedor usado')
        self.assertFalse(CadastroFinanceiro.query.filter_by(nome='Fornecedor usado').one().ativo)
        self.post('/financeiro/clientes/novo', nome='Cliente sem contrato', ativo='1')
        avulso = ClienteFinanceiro.query.filter_by(nome='Cliente sem contrato').one()
        self.post(f'/financeiro/clientes/{avulso.id}/excluir')
        self.assertIsNone(ClienteFinanceiro.query.filter_by(nome='Cliente sem contrato').first())

    def test_opcoes_iniciais_do_financeiro_podem_ser_editadas_e_excluidas(self):
        for tipo, editar, excluir in [('fornecedores', 'Start', 'Edeltec'), ('formas_pagamento', 'Parcelado', 'Financiado')]:
            raiz = '/financeiro/cadastros/' + tipo
            html = self.client.get(raiz).get_data(as_text=True)
            self.assertNotIn('Sugestão', html)
            self.assertEqual(self.client.get(f'{raiz}/opcao/editar?nome={editar}').status_code, 200)
            self.assertEqual(self.post(f'{raiz}/opcao/editar?nome={editar}', nome='Opção atualizada').status_code, 302)
            self.assertEqual(self.post(f'{raiz}/opcao/excluir?nome={excluir}').status_code, 302)
            html = self.client.get(raiz).get_data(as_text=True)
            self.assertIn('Opção atualizada', html)
            self.assertNotIn(f'<td>{editar}</td>', html)
            self.assertNotIn(f'<td>{excluir}</td>', html)

    def test_queries_by_note_and_registration_responsible(self):
        c=self.contrato('venda','VENDA-UM')
        c.parcelas[0].nota_kit='NOTA-BUSCA'
        outro=self.contrato('manutencao_sfv','SERVICO-DOIS')
        outro.criado_por=2
        db.session.commit()
        text=self.client.get('/financeiro/relatorios/exportar?busca=NOTA-BUSCA').data.decode('utf-8-sig')
        self.assertEqual(len(text.strip().splitlines()),2)
        self.assertIn('VENDA-UM',text)
        self.assertNotIn('SERVICO-DOIS',text)
        text=self.client.get('/financeiro/relatorios/exportar?responsavel_id=2').data.decode('utf-8-sig')
        self.assertIn('SERVICO-DOIS',text)
        self.assertNotIn('VENDA-UM',text)
        self.assertEqual(self.client.get('/financeiro/relatorios/exportar?responsavel_id=abc').status_code,400)
        html=self.client.get('/financeiro/consultas?busca=NOTA-BUSCA').get_data(as_text=True)
        self.assertIn('NOTA-BUSCA',html)

    def test_excel_exports_have_numeric_values_and_safe_text(self):
        import io
        from openpyxl import load_workbook
        self.post('/financeiro/clientes/novo',nome='=Nome de teste',ativo='1')
        cadastro=ClienteFinanceiro.query.one()
        self.post('/financeiro/contratos/novo',codigo='XLSX',cliente_id=str(cadastro.id),modalidade='venda',
            quantidade_parcelas='2',primeiro_vencimento='2026-01-10',base_mensal='250,50')
        for path in ['/financeiro/exportacoes/cadastros?conjunto=clientes&formato=xlsx',
            '/financeiro/exportacoes/cadastros?conjunto=contratos&formato=xlsx',
            '/financeiro/relatorios/exportar?formato=xlsx']:
            response=self.client.get(path)
            self.assertEqual(response.status_code,200,path)
            book=load_workbook(io.BytesIO(response.data));sheet=book.active
            self.assertEqual(sheet.max_row,2 if 'clientes&' in path or 'contratos&' in path else 3)
            self.assertEqual(sheet.freeze_panes,'A2')
            for row in sheet:
                for cell in row:
                    self.assertNotEqual(cell.data_type,'f')
            if 'relatorios/' in path:
                self.assertEqual(sheet['G2'].value,250.5)
                self.assertEqual(sheet['G2'].data_type,'n')
            book.close()
        self.assertEqual(self.client.get('/financeiro/relatorios/exportar?formato=exe').status_code,400)
        self.assertEqual(self.client.get('/financeiro/exportacoes/cadastros?conjunto=outro').status_code,400)


if __name__=='__main__':unittest.main()
