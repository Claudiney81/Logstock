import calendar
import csv
import io
import json
import re
import secrets
from uuid import uuid4
from decimal import Decimal, ROUND_HALF_UP
from functools import wraps

from flask import Blueprint, abort, current_app, flash, g, redirect, render_template, request, session, url_for, Response, send_file
from flask_login import current_user, login_required
from itsdangerous import BadSignature, URLSafeTimedSerializer
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import joinedload, selectinload
from sqlalchemy.orm.exc import StaleDataError
from sqlalchemy import func, or_, text
from werkzeug.utils import secure_filename

from app.extensions import db
from app.financeiro_importacao import LIMITE_ARQUIVO, chave_cliente, ler_clientes, ler_lancamentos_cliente
from app.financeiro_importacao_lote import gravar_lote, ler_lote, modelo_excel, validar_lote
from app.financeiro_models import CadastroFinanceiro, ClienteFinanceiro, ContratoFinanceiro, ParcelaFinanceira, RecebimentoFinanceiro, EventoFinanceiro
from app.financeiro_models import NomeModeloFinanceiro
from app.models import Usuario
from app.financeiro_service import (
    FORMAS_PAGAMENTO, FORNECEDORES, MODALIDADES, MODELOS_LEGADOS, MODELOS_NEGOCIO,
    adiar_vencimento_mensal, dinheiro, data_valida, fator_reajuste_comodato,
    percentual_comodato_variavel, previsao_comodato_reajustado,
    gerar_parcelas, projecao_variavel, ajustar_previsao, valor_medicao, variacao_medicao, resumo, resumo_contrato, situacao, vencimento_mensal,
)
from app.utils.datas import hoje_local
from app.utils.busca import contem_busca, normalizar_busca

bp = Blueprint('financeiro', __name__, url_prefix='/financeiro')


@bp.app_template_filter('numero_nf')
def numero_nf(valor):
    import re
    return re.sub(r'^NF(?:\s*[-.:]\s*|\s+)', '', valor, flags=re.IGNORECASE)


@bp.app_template_filter('detalhe_financeiro')
def detalhe_financeiro(texto):
    import re
    def moeda(valor):
        return 'R$ ' + f'{Decimal(valor):,.2f}'.replace(',', '_').replace('.', ',').replace('_', '.')
    apuracao = re.fullmatch(r'Valor anterior: (None|[\d.]+); novo: ([\d.]+)\.\s*(.*)', texto)
    if apuracao:
        anterior, novo, motivo = apuracao.groups()
        descricao = ('Valor definido: ' + moeda(novo) if anterior == 'None'
                     else moeda(anterior) + ' → ' + moeda(novo))
        return descricao + ('. Motivo: ' + motivo if motivo and motivo != 'ND' else '')
    pagamento = re.fullmatch(r'Recebimento integral: ([\d.]+); data: (\d{4})-(\d{2})-(\d{2})\.', texto)
    if pagamento:
        valor, ano, mes, dia = pagamento.groups()
        return f'{moeda(valor)} recebido em {dia}/{mes}/{ano}.'
    return texto.replace('Nota do kit: ', 'NF ').replace('None', 'Não informado')
OPERACOES = {'consultar', 'cadastros', 'contratos', 'apurar', 'receber', 'relatorios', 'exportar'}
CADASTROS = {'fornecedores':'Fornecedores','formas_pagamento':'Formas de pagamento'}
LIMITE_PREVIA_FINANCEIRA = 8 * 1024 * 1024


def opcoes_cadastro(tipo,padrao,usados):
    itens=CadastroFinanceiro.query.filter_by(tipo=tipo).all()
    inativos={i.nome.casefold() for i in itens if not i.ativo}
    return sorted({nome for nome in [*padrao,*usados,*[i.nome for i in itens if i.ativo]]
        if nome and nome.casefold() not in inativos},key=str.casefold)


def permitido(operacao):
    perfil = getattr(current_user, 'perfil', None)
    padrao = {'admin': OPERACOES, 'financeiro': OPERACOES, 'gerente': OPERACOES}
    permissoes = current_app.config.get('FINANCEIRO_PERMISSOES', padrao)
    return current_app.config.get('FINANCEIRO_HABILITADO', False) and operacao in permissoes.get(perfil, ())


def pode_importar_dados():
    return (getattr(current_user, 'perfil', None) == 'admin'
            and all(permitido(op) for op in ('consultar', 'cadastros', 'contratos', 'receber')))


def acesso(operacao):
    def decorator(func):
        @wraps(func)
        @login_required
        def wrapped(*args, **kwargs):
            if not current_app.config.get('FINANCEIRO_HABILITADO', False):
                abort(404)
            if not permitido(operacao):
                abort(403)
            if request.method == 'POST':
                esperado = session.get('financeiro_csrf', '')
                recebido = request.form.get('csrf_token', '')
                if not esperado or not secrets.compare_digest(esperado, recebido):
                    abort(400, 'Formulário expirado. Atualize a página.')
            return func(*args, **kwargs)
        return wrapped
    return decorator


def nomes_modelos():
    if 'nomes_modelos_financeiros' not in g:
        g.nomes_modelos_financeiros = {**MODELOS_NEGOCIO, **{
            item.codigo: item.nome for item in NomeModeloFinanceiro.query.all() if item.codigo in MODELOS_NEGOCIO or item.codigo.startswith("tipo_")
        }}
        g.nomes_modelos_financeiros['venda_avulsa'] = MODELOS_NEGOCIO['venda_avulsa']
    return g.nomes_modelos_financeiros


def nomes_modalidades():
    nomes = nomes_modelos()
    return {**nomes, **{codigo: nomes[modelo] for codigo, modelo in MODELOS_LEGADOS.items()}}


def modelos_do_cliente(cliente):
    if cliente is None:
        return nomes_modelos()
    usados = {MODELOS_LEGADOS.get(c.modalidade, c.modalidade) for c in cliente.contratos}
    return {codigo: nome for codigo, nome in nomes_modelos().items() if codigo in usados}


@bp.app_context_processor
def contexto():
    def token():
        if 'financeiro_csrf' not in session:
            session['financeiro_csrf'] = secrets.token_urlsafe(32)
        return session['financeiro_csrf']
    consultar_nomes = request.blueprint == 'financeiro' and permitido('consultar')
    return dict(financeiro_permitido=permitido, financeiro_token=token, quadros_financeiros=QUADROS_FINANCEIROS,
                financeiro_pode_importar=pode_importar_dados,
                modalidades_financeiras=nomes_modalidades() if consultar_nomes else MODALIDADES,
                modelos_negocio=nomes_modelos() if consultar_nomes else MODELOS_NEGOCIO, situacao_financeira=situacao,
                resumo_contrato=resumo_contrato, projecao_variavel=projecao_variavel,
                valor_contrato_relatorio=valor_contrato_relatorio,
                fator_reajuste_comodato=fator_reajuste_comodato,
                percentual_comodato_variavel=percentual_comodato_variavel,
                sugestoes_clientes=lambda: db.session.query(ClienteFinanceiro.id, ClienteFinanceiro.nome, ClienteFinanceiro.documento)
                    .order_by(ClienteFinanceiro.nome).all())


SITUACOES_RELATORIO = {
    'Pago': 'Recebido',
    'A vencer': 'A receber',
    'Vence hoje': 'A receber',
    'Atrasado': 'Em atraso',
    'Aguardando apuração': 'Aguardando medição',
}

QUADROS_FINANCEIROS = {
    'completo': 'Relatório geral',
    'comodato_fixo': MODELOS_NEGOCIO['comodato_fixo'],
    'comodato_variavel': MODELOS_NEGOCIO['comodato_variavel'],
    'vendas': 'Vendas',
    'venda_sistema': MODELOS_NEGOCIO['venda'],
    'venda_avulsa': MODELOS_NEGOCIO['venda_avulsa'],
    'manutencao': MODELOS_NEGOCIO['manutencao'],
}
MODALIDADES_POR_QUADRO = {
    'comodato_fixo': ('comodato_fixo',),
    'comodato_variavel': ('comodato_variavel',),
    'vendas': ('venda', 'venda_avulsa'),
    'venda_sistema': ('venda',),
    'venda_avulsa': ('venda_avulsa',),
    'manutencao': ('manutencao', *(antigo for antigo, atual in MODELOS_LEGADOS.items() if atual == 'manutencao')),
}
# Mantém os endereços e as exportações dos relatórios agrupados anteriores.
QUADROS_ANTIGOS = {
    'comodatos': ('Comodatos', ('comodato_fixo', 'comodato_variavel')),
    'vendas_manutencao': ('Vendas e manutenções', ('vendas', 'manutencao')),
}
FILTROS_RELATORIO_GERAL = ('quadro', 'inicio', 'fim', 'competencia', 'visao', 'busca', 'cliente_id', 'cliente_legado')


def periodo_relatorio(args):
    dados = dict(args)
    mes = dados.get('competencia', '').strip()
    if mes:
        if not re.fullmatch(r'[0-9]{4}-(0[1-9]|1[0-2])', mes) or mes.startswith('0000'):
            abort(400, 'Informe uma competência válida com mês e ano.')
        ano, numero = map(int, mes.split('-'))
        dados.update(inicio=f'{mes}-01', fim=f'{mes}-{calendar.monthrange(ano, numero)[1]}')
    return dados


def modalidades_do_quadro(quadro):
    grupos = QUADROS_ANTIGOS[quadro][1] if quadro in QUADROS_ANTIGOS else (quadro,)
    return [m for grupo in grupos for m in MODALIDADES_POR_QUADRO.get(grupo, ())]


def filtros(args=None, carregar_relacoes=False, incluir_pendentes_por_vencimento=False):
    args = request.args if args is None else args
    query = ParcelaFinanceira.query.join(ContratoFinanceiro)
    contrato = args.get('contrato_id', args.get('contrato', '')).strip()
    cliente_id = args.get('cliente_id', '').strip()
    cliente_legado = args.get('cliente_legado', '')
    quadro = args.get('quadro', '')
    modalidades = modalidades_do_quadro(quadro)
    if modalidades:
        query = query.filter(ContratoFinanceiro.modalidade.in_(modalidades))
    modalidade = args.get('modalidade', '').strip()
    fornecedor = args.get('fornecedor', '').strip()
    inicio = args.get('inicio', '').strip()
    fim = args.get('fim', '').strip()
    tipo = args.get('tipo', 'cobrancas')
    status = args.get('situacao', '')
    situacoes = {chave for chave, rotulo in SITUACOES_RELATORIO.items() if status in (chave, rotulo)}
    busca = args.get('busca','').strip()
    responsavel = args.get('responsavel_id','').strip()
    if busca:
        documento = busca.translate(str.maketrans('', '', './- '))
        busca_documento = documento if documento.isdigit() and len(documento) in (11, 14) else busca
        query=query.outerjoin(ClienteFinanceiro).filter(or_(
            contem_busca(ContratoFinanceiro.cliente,busca),contem_busca(ClienteFinanceiro.nome,busca),
            contem_busca(ClienteFinanceiro.documento,busca_documento),contem_busca(ContratoFinanceiro.codigo,busca),
            contem_busca(ParcelaFinanceira.nota_kit,busca)))
    if responsavel:
        if not responsavel.isdigit():
            raise ValueError('Responsável inválido.')
        query=query.filter(ContratoFinanceiro.criado_por==int(responsavel))
    if tipo not in ('cobrancas', 'recebimentos', 'a_receber'):
        raise ValueError('Tipo de relatório inválido.')
    if status and not situacoes:
        raise ValueError('Situação inválida.')
    if contrato:
        if not contrato.isdigit():
            raise ValueError('Contrato inválido.')
        query = query.filter(ContratoFinanceiro.id == int(contrato))
    if cliente_id:
        if not cliente_id.isdigit():
            raise ValueError('Cliente inválido.')
        query = query.filter(ContratoFinanceiro.cliente_id == int(cliente_id))
    elif cliente_legado:
        query = query.filter(ContratoFinanceiro.cliente_id.is_(None),
                             ContratoFinanceiro.cliente == cliente_legado)
    if modalidade:
        if modalidade not in nomes_modalidades():
            raise ValueError('Modelo de negócio inválido.')
        equivalentes = [antigo for antigo, atual in MODELOS_LEGADOS.items() if atual == modalidade]
        query = query.filter(ContratoFinanceiro.modalidade.in_([modalidade, *equivalentes]))
    if fornecedor:
        query = query.filter(contem_busca(ContratoFinanceiro.fornecedor, fornecedor))
    coluna = ParcelaFinanceira.vencimento
    if tipo == 'recebimentos':
        query = query.join(RecebimentoFinanceiro)
        coluna = RecebimentoFinanceiro.data_pagamento
    elif tipo == 'a_receber':
        query = query.filter(ParcelaFinanceira.valor_real.isnot(None), ~ParcelaFinanceira.recebimentos.any())
    di = data_valida(inicio) if inicio else None
    df = data_valida(fim) if fim else None
    if di and df and di > df:
        raise ValueError('O início deve ser anterior ou igual ao fim.')
    if di:
        query = query.filter(coluna >= di)
    if df:
        query = query.filter(coluna <= df)
    if carregar_relacoes:
        query = query.options(
            joinedload(ParcelaFinanceira.contrato).joinedload(ContratoFinanceiro.cadastro_cliente),
            joinedload(ParcelaFinanceira.contrato).selectinload(ContratoFinanceiro.parcelas)
                .selectinload(ParcelaFinanceira.recebimentos),
            selectinload(ParcelaFinanceira.recebimentos),
        )
    parcelas = query.order_by(ParcelaFinanceira.vencimento, ParcelaFinanceira.id).all()
    if incluir_pendentes_por_vencimento and status in ('A vencer', 'Vence hoje', 'Atrasado'):
        hoje = hoje_local()
        parcelas = [p for p in parcelas if not p.recebimentos and (
            (status == 'A vencer' and p.vencimento > hoje) or
            (status == 'Vence hoje' and p.vencimento == hoje) or
            (status == 'Atrasado' and p.vencimento < hoje)
        )]
    elif status:
        parcelas = [p for p in parcelas if situacao(p) in situacoes]
    return parcelas


@bp.get('/')
@acesso('consultar')
def index():
    return lancamentos()


@bp.get('/contratos')
@acesso('consultar')
def contratos():
    query = ContratoFinanceiro.query.outerjoin(ClienteFinanceiro)
    busca = request.args.get('busca', '').strip()
    if busca:
        query = query.filter(or_(contem_busca(ContratoFinanceiro.cliente,busca),
            contem_busca(ClienteFinanceiro.nome,busca),contem_busca(ContratoFinanceiro.codigo,busca)))
    contratos = query.order_by(ContratoFinanceiro.id.desc()).all()
    return render_template('financeiro/index.html', contratos=contratos,
                           totais=resumo(ParcelaFinanceira.query.all()))


def validar_pagamento_a_vista(forma, quantidade):
    if quantidade != 1 and ' '.join(normalizar_busca(forma).split()) == 'a vista':
        raise ValueError('Pagamento à vista deve ter exatamente uma parcela.')


def validar_nota_fiscal(nota):
    if len(nota) > 80:
        raise ValueError('O número da NF deve ter até 80 caracteres.')
    if nota and not any(caractere in '0123456789' for caractere in nota):
        raise ValueError('Informe pelo menos um número na NF.')


@bp.route('/contratos/novo', methods=['GET', 'POST'])
@acesso('contratos')
def novo():
    if request.method == 'POST':
        try:
            codigo = request.form.get('codigo', '').strip() or ('CTR-' + uuid4().hex[:12].upper())
            cliente_id = request.form.get('cliente_id', '')
            cadastro = db.session.get(ClienteFinanceiro, int(cliente_id)) if cliente_id.isdigit() else None
            if not cadastro or not cadastro.ativo:
                raise ValueError('Selecione um cliente ativo do cadastro.')
            cliente = cadastro.nome
            modalidade = request.form.get('modalidade')
            # Serializa a criação do contrato com a exclusão do tipo.
            valido = modalidade in MODALIDADES or (
                modalidade and modalidade.startswith('tipo_') and
                NomeModeloFinanceiro.query.filter_by(codigo=modalidade).with_for_update().first() is not None
            )
            if not codigo or len(codigo) > 80 or not cliente or len(cliente) > 160 or not valido:
                raise ValueError('Informe código, cliente e modelo de negócio válidos.')
            fixo = modalidade == 'comodato_fixo'
            variavel = modalidade == 'comodato_variavel'
            nova_variavel = variavel and ('previsao_geracao' in request.form or 'tarifa_kwh' in request.form)
            if fixo:
                quantidade = 60
            elif variavel:
                quantidade = 14 * 12
            else:
                quantidade = int(request.form.get('quantidade_parcelas', '0'))
            if not fixo and not 1 <= quantidade <= 600:
                raise ValueError('O contrato deve ter entre 1 e 600 parcelas.')
            forma = None if nova_variavel or fixo else request.form.get('forma_pagamento', '').strip()[:80]
            if not fixo:
                validar_pagamento_a_vista(forma, quantidade)
            datas = [] if nova_variavel or fixo else request.form.getlist('vencimentos')
            vencimentos = [data_valida(data) for data in datas]
            if not fixo and request.form.get('calendario') and len(vencimentos) != quantidade:
                raise ValueError('Preencha o vencimento de cada parcela.')
            if vencimentos and (len(vencimentos) != quantidade or vencimentos != sorted(vencimentos)):
                raise ValueError('Informe todas as datas em ordem de vencimento.')
            inicial = vencimentos[0] if vencimentos else data_valida(request.form.get('primeiro_vencimento'))
            if inicial.year + quantidade // 12 > 9998:
                raise ValueError('Período do contrato inválido.')
            total = None if nova_variavel or fixo else dinheiro(request.form.get('valor_total'), opcional=True)
            previsao_geracao = tarifa_kwh = None
            valores = None
            valores_informados = request.form.getlist('valores_parcelas')
            if fixo:
                base = dinheiro(request.form.get('base_mensal'))
                if base <= 0:
                    raise ValueError('Informe o valor da parcela acima de zero.')
                total = dinheiro(base * quantidade)
            if vencimentos and valores_informados:
                valores = [dinheiro(valor) for valor in valores_informados]
                if len(valores) != quantidade or any(valor <= 0 for valor in valores):
                    raise ValueError('Informe um valor positivo para cada parcela.')
                soma = dinheiro(sum(valores))
                if total is not None and total != soma:
                    raise ValueError('A soma das parcelas deve ser igual ao valor total informado.')
                total = soma
            if nova_variavel:
                previsao_geracao = dinheiro(request.form.get('previsao_geracao'))
                tarifa_kwh = dinheiro(request.form.get('tarifa_kwh'))
                if previsao_geracao <= 0 or tarifa_kwh <= 0:
                    raise ValueError('Informe a base contratada em kWh e a tarifa por kWh acima de zero.')
                base = previsao_geracao
            elif vencimentos and not variavel and not fixo:
                if total is None or total < Decimal('.01') * quantidade:
                    raise ValueError('O valor total precisa cobrir pelo menos um centavo por parcela.')
                base = (total / quantidade).quantize(Decimal('.01'))
            elif vencimentos and variavel and total is not None:
                base = total / quantidade
            elif fixo:
                pass
            else:
                base = dinheiro(request.form.get('base_mensal'))
                if not variavel:
                    soma = dinheiro(str(base * quantidade))
                    if total is not None and total != soma:
                        raise ValueError('A soma das parcelas deve ser igual ao valor total informado.')
                    total = soma
            contrato = ContratoFinanceiro(
                codigo=codigo, cliente=cliente, cliente_id=cadastro.id, modalidade=modalidade,
                fornecedor=request.form.get('fornecedor', '').strip()[:160],
                forma_pagamento=forma,
                quantidade_parcelas=quantidade, primeiro_vencimento=inicial,
                base_mensal=base,
                valor_total=total,
                previsao_geracao=previsao_geracao, tarifa_kwh=tarifa_kwh,
                observacao=request.form.get('observacao', '').strip(),
                criado_por=current_user.id,
                demonstracao=bool(current_app.config.get('FINANCEIRO_DEMONSTRACAO')),
            )
            gerar_parcelas(contrato, vencimentos, valores, total_variavel=total if variavel and vencimentos else None)
            nota = request.form.get('nota_kit', '').strip()
            validar_nota_fiscal(nota)
            for parcela in contrato.parcelas:
                parcela.nota_kit = nota or None
            db.session.add(contrato)
            db.session.commit()
            flash('Contrato criado com suas parcelas.', 'success')
            destino = url_for('financeiro.lancamentos', contrato_id=contrato.id) if vencimentos else url_for('financeiro.contrato', contrato_id=contrato.id)
            return redirect(destino)
        except (ValueError, IntegrityError) as erro:
            db.session.rollback()
            flash(str(erro) if isinstance(erro, ValueError) else 'Já existe um contrato com esse código.', 'danger')
    usados = db.session.query(ContratoFinanceiro.fornecedor, ContratoFinanceiro.forma_pagamento).distinct().all()
    return render_template('financeiro/novo.html',
        clientes=ClienteFinanceiro.query.filter_by(ativo=True).order_by(ClienteFinanceiro.nome).all(),
        fornecedores=opcoes_cadastro('fornecedores', FORNECEDORES, [f for f, _ in usados]),
        formas_pagamento=opcoes_cadastro('formas_pagamento', FORMAS_PAGAMENTO, [p for _, p in usados]))


@bp.get('/contratos/<int:contrato_id>')
@acesso('consultar')
def contrato(contrato_id):
    item = db.get_or_404(ContratoFinanceiro, contrato_id)
    eventos = EventoFinanceiro.query.join(ParcelaFinanceira).filter(
        ParcelaFinanceira.contrato_id == item.id, EventoFinanceiro.acao != 'acordo_contrato'
    ).order_by(EventoFinanceiro.id.desc()).all()
    return render_template('financeiro/contrato.html', contrato=item, eventos=eventos,
                           projecao_contrato=projetar_contrato(item),
                           meses_sem_cobranca=agrupar_meses_sem_cobranca(eventos))


@bp.post('/contratos/<int:contrato_id>/fornecedor')
@acesso('contratos')
def editar_fornecedor_contrato(contrato_id):
    item = db.get_or_404(ContratoFinanceiro, contrato_id)
    fornecedor = request.form.get('fornecedor', item.fornecedor or '').strip() or None
    forma = request.form.get('forma_pagamento', item.forma_pagamento or '').strip() or None
    if item.previsao_geracao is not None:
        forma = None
    if forma != item.forma_pagamento:
        try:
            validar_pagamento_a_vista(forma, len(item.parcelas))
        except ValueError as erro:
            flash(str(erro), 'danger')
            return redirect(url_for('financeiro.contrato', contrato_id=item.id))
    if len(fornecedor or '') > 160 or len(forma or '') > 80:
        flash('Confira o limite de caracteres do fornecedor e da forma de pagamento.', 'danger')
    elif (fornecedor, forma) != (item.fornecedor, item.forma_pagamento):
        item.fornecedor = fornecedor
        item.forma_pagamento = forma
        db.session.commit()
        flash('Dados do contrato atualizados.', 'success')
    return redirect(url_for('financeiro.contrato', contrato_id=item.id))


def validar_versao(parcela):
    if request.form.get('versao') != str(parcela.versao):
        raise ValueError('A parcela foi alterada. Atualize a página antes de continuar.')


@bp.post('/parcelas/<int:parcela_id>/apurar')
@acesso('apurar')
def apurar(parcela_id):
    parcela = db.get_or_404(ParcelaFinanceira, parcela_id)
    contrato_id = parcela.contrato_id
    try:
        validar_versao(parcela)
        if parcela.recebimentos:
            raise ValueError('Parcela paga não pode ter seu valor alterado.')
        data_editada = request.form.get('vencimento')
        leitura = request.form.get('geracao_kwh', '').strip()
        anterior_kwh = parcela.geracao_kwh
        if 'tarifa_inicial' in request.form:
            raise ValueError('Atualize a tela e informe somente a leitura em kWh.')
        if request.form.get('medir') and not leitura:
            raise ValueError('Informe a leitura em kWh.')
        if leitura:
            contrato = parcela.contrato
            if contrato.modalidade != 'comodato_variavel':
                raise ValueError('Contrato sem tarifa para cálculo por kWh.')
            if not re.fullmatch(r'(?:[0-9]+(?:[,.][0-9]{1,2})?|[0-9]{1,3}(?:\.[0-9]{3})+,[0-9]{1,2})', leitura):
                raise ValueError('Informe a geração em kWh com até duas casas decimais.')
            parcela.geracao_kwh = dinheiro(leitura)
            valor = previsao_comodato_reajustado(parcela.geracao_kwh, parcela.numero, tarifa_medicao(contrato))
        else:
            valor = dinheiro(request.form.get('valor_real'), opcional=data_editada is not None and parcela.valor_real is None)
            if parcela.contrato.modalidade == 'comodato_variavel' and parcela.contrato.tarifa_kwh and valor != parcela.valor_real:
                raise ValueError('Informe a geração do mês em kWh.')
            if anterior_kwh is not None and valor != parcela.valor_real:
                raise ValueError('Informe a geração do mês para alterar o valor.')
        motivo = request.form.get('observacao', '').strip()
        if leitura and request.form.get('medir') == '1':
            motivo = f'Medição mensal. Tarifa inicial usada: R$ {tarifa_medicao(contrato)}/kWh.'
        nota = request.form.get('nota_kit', parcela.nota_kit or '').strip()
        if nota != (parcela.nota_kit or ''):
            validar_nota_fiscal(nota)
        vencimento = data_valida(data_editada) if data_editada is not None else parcela.vencimento
        if anterior_kwh == parcela.geracao_kwh and parcela.valor_real == valor and (parcela.nota_kit or '') == nota and parcela.vencimento == vencimento:
            flash('Nenhuma alteração: valor e nota já estão salvos.', 'info')
            destino = ('financeiro.lancamento' if request.form.get('destino') == 'lancamento'
                       else 'financeiro.contrato')
            return redirect(url_for(destino, **({'parcela_id': parcela_id} if destino.endswith('lancamento')
                                                else {'contrato_id': contrato_id})))
        if parcela.valor_real is not None and not motivo:
            raise ValueError('Informe o motivo da alteração do valor já apurado.')
        anterior = parcela.valor_real
        contrato = parcela.contrato
        if anterior != valor and contrato.valor_total is not None and contrato.modalidade != 'comodato_variavel':
            soma = resumo_contrato(contrato)['soma_parcelas']
            soma += (valor if valor is not None else parcela.previsao) - (
                anterior if anterior is not None else parcela.previsao
            )
            if soma != contrato.valor_total:
                raise ValueError('A soma das parcelas precisa ser igual ao valor contratado. Use Editar parcelas → Ajustar parcelamento para redistribuir o saldo.')
        anterior_vencimento = parcela.vencimento
        nota_anterior = parcela.nota_kit or ''
        parcela.valor_real = valor
        parcela.vencimento = vencimento
        parcela.nota_kit = nota
        parcela.versao += 1
        if anterior_kwh != parcela.geracao_kwh:
            motivo = f'Geração mensal: {parcela.geracao_kwh} kWh. {motivo}'
        if anterior != valor or nota_anterior != nota or anterior_kwh != parcela.geracao_kwh:
            registrar_evento(parcela, 'apuracao', f'Valor anterior: {anterior}; novo: {valor}. {motivo}')
        if anterior_vencimento != vencimento:
            db.session.add(EventoFinanceiro(parcela_id=parcela.id, usuario_id=current_user.id,
                acao='dados_parcela', detalhe=f'Vencimento alterado de {anterior_vencimento:%d/%m/%Y} para {vencimento:%d/%m/%Y}. {motivo}'))
        db.session.commit()
        flash('Parcela atualizada.', 'success')
        if resumo_contrato(parcela.contrato)['divergente']:
            flash('A soma das parcelas difere do valor contratado. Confira o resumo do contrato.', 'warning')
        if permitido('receber') and request.form.get('destino') == 'lancamento' and parcela.valor_real is not None:
            return redirect(url_for('financeiro.lancamento', parcela_id=parcela_id, acao='receber'))
    except (ValueError, StaleDataError) as erro:
        db.session.rollback()
        flash(str(erro) if isinstance(erro, ValueError) else 'A parcela foi alterada por outro operador. Atualize a página.', 'danger')
    if request.form.get('destino') == 'lancamento':
        return redirect(url_for('financeiro.lancamento',parcela_id=parcela_id))
    return redirect(url_for('financeiro.contrato', contrato_id=contrato_id))


@bp.post('/parcelas/<int:parcela_id>/receber')
@acesso('receber')
def receber(parcela_id):
    parcela = db.get_or_404(ParcelaFinanceira, parcela_id)
    contrato_id = parcela.contrato_id
    try:
        validar_versao(parcela)
        if parcela.valor_real is None:
            if parcela.contrato.modalidade != 'comodato_variavel' or not permitido('apurar'):
                raise ValueError('Informe o valor real antes de registrar o recebimento.')
            if request.form.get('registrar_leitura') != '1':
                raise ValueError('Atualize a página e confirme o valor recebido pela leitura.')
            parcela.valor_real = dinheiro(request.form.get('valor'))
            if parcela.valor_real <= 0:
                raise ValueError('Informe um recebimento positivo.')
            registrar_evento(parcela, 'apuracao', f'Valor apurado no pagamento: {parcela.valor_real:.2f}.')
        if parcela.recebimentos:
            raise ValueError('Esta parcela já está paga.')
        valor = dinheiro(request.form.get('valor'))
        if valor == 0 and parcela.valor_real != 0:
            raise ValueError('Informe um recebimento positivo.')
        destino_saldo = request.form.get('destino_saldo', 'transferir')
        if destino_saldo not in ('transferir', 'encerrar', 'seguinte'):
            raise ValueError('Escolha o que fazer com a diferença.')
        data = data_valida(request.form.get('data_pagamento'))
        if data > hoje_local():
            raise ValueError('A data de pagamento não pode estar no futuro.')
        valor_da_parcela = parcela.valor_real
        diferenca = valor - valor_da_parcela
        motivo = request.form.get('motivo_diferenca', '').strip()
        if diferenca and (not motivo or len(motivo) > 500):
            raise ValueError('Informe o motivo da diferença do pagamento em até 500 caracteres.')
        transferir = valor < valor_da_parcela and destino_saldo == 'transferir'
        incorporar = valor < valor_da_parcela and destino_saldo == 'seguinte'
        seguinte = None
        if incorporar:
            seguinte = next(iter(parcelas_seguintes(parcela)), None)
            if (seguinte is None or seguinte.valor_real is None
                    or request.form.get('parcela_saldo') != str(seguinte.id)
                    or request.form.get(f'versao_{seguinte.id}') != str(seguinte.versao)):
                raise ValueError('Confira a próxima parcela em aberto. Ela precisa ter um valor definido para receber a diferença.')
        reagendar_pagamento(parcela, valor if transferir else valor_da_parcela, data)
        if incorporar:
            incorporar_saldo_na_seguinte(parcela, seguinte, valor)
        if diferenca:
            descricao = 'a mais' if diferenca > 0 else 'a menos'
            registrar_evento(parcela, 'diferenca_recebimento',
                f'Recebimento de {abs(diferenca):.2f} {descricao}. '
                f'Valor da parcela: {valor_da_parcela:.2f}. Valor recebido: {valor:.2f}. Motivo: {motivo}.')
        desconto = valor_da_parcela - valor if valor < valor_da_parcela and destino_saldo == 'encerrar' else 0
        registrar_recebimento(parcela, valor, data, desconto=desconto)
        db.session.commit()
        flash('Recebimento registrado.', 'success')
    except (ValueError, IntegrityError, StaleDataError) as erro:
        db.session.rollback()
        flash(str(erro) if isinstance(erro, ValueError) else 'Parcela já processada por outro operador. Atualize a página.', 'danger')
    if request.form.get('destino') == 'lancamento':
        return redirect(url_for('financeiro.lancamento',parcela_id=parcela_id))
    return redirect(url_for('financeiro.contrato', contrato_id=contrato_id))


@bp.post('/parcelas/<int:parcela_id>/data-pagamento')
@acesso('receber')
def editar_data_pagamento(parcela_id):
    parcela = db.get_or_404(ParcelaFinanceira, parcela_id)
    try:
        validar_versao(parcela)
        if not parcela.recebimentos:
            raise ValueError('Esta parcela ainda não tem pagamento registrado.')
        recebimento = parcela.recebimentos[0]
        data = data_valida(request.form.get('data_pagamento'))
        if data > hoje_local():
            raise ValueError('A data de pagamento não pode estar no futuro.')
        anterior = recebimento.data_pagamento
        if data != anterior:
            recebimento.data_pagamento = data
            parcela.versao += 1
            registrar_evento(parcela, 'data_pagamento',
                f'Data do pagamento alterada de {anterior:%d/%m/%Y} para {data:%d/%m/%Y}.')
            db.session.commit()
            flash('Data do pagamento atualizada.', 'success')
    except (ValueError, StaleDataError) as erro:
        db.session.rollback()
        flash(str(erro) if isinstance(erro, ValueError) else 'O pagamento mudou. Confira a data novamente.', 'danger')
    return redirect(url_for('financeiro.lancamento', parcela_id=parcela_id))


@bp.post('/parcelas/<int:parcela_id>/corrigir-recebimento')
@acesso('receber')
def corrigir_recebimento(parcela_id):
    parcela = db.get_or_404(ParcelaFinanceira, parcela_id)
    try:
        validar_versao(parcela)
        if not parcela.recebimentos or parcela.valor_real is None:
            raise ValueError('Esta parcela não tem um recebimento com valor definido para corrigir.')
        recebimento = parcela.recebimentos[0]
        valor = dinheiro(request.form.get('valor_recebido'))
        if valor == recebimento.valor:
            flash('O valor do recebimento já está atualizado.', 'info')
            return redirect(url_for('financeiro.lancamento', parcela_id=parcela_id))
        if valor <= 0:
            raise ValueError('Informe um valor positivo para o recebimento.')
        motivo = request.form.get('motivo', '').strip()
        if not motivo or len(motivo) > 500:
            raise ValueError('Informe o motivo da correção em até 500 caracteres.')

        saldo = parcela.valor_real - valor
        destino = request.form.get('destino_diferenca')
        if saldo > 0 and destino not in ('transferir', 'desconto'):
            raise ValueError('Escolha se a diferença ficará em aberto ou será registrada como desconto.')
        anterior = recebimento.valor
        parcela.versao += 1
        if saldo < 0:
            revogar_saldo_transferido(parcela, -saldo)
        elif saldo and destino == 'transferir':
            vencimento = data_valida(request.form.get('vencimento_diferenca'))
            transferir_saldo_para_fim(parcela, valor, recebimento.data_pagamento, vencimento)
        recebimento.valor = valor
        recebimento.desconto = saldo if saldo > 0 and destino == 'desconto' else 0
        detalhe = f'Recebimento corrigido de {anterior:.2f} para {valor:.2f}. Motivo: {motivo}.'
        if recebimento.desconto:
            detalhe += f' Desconto registrado: {saldo:.2f}.'
        registrar_evento(parcela, 'correcao_recebimento', detalhe)
        db.session.commit()
        flash('Recebimento corrigido e registrado no histórico do contrato.', 'success')
    except (ValueError, IntegrityError, StaleDataError) as erro:
        db.session.rollback()
        flash(str(erro) if isinstance(erro, ValueError) else 'O recebimento ou o calendário mudou. Atualize a página.', 'danger')
    return redirect(url_for('financeiro.lancamento', parcela_id=parcela_id, acao='corrigir'))


def registrar_recebimento(parcela, valor, data, *, desconto=0):
    if parcela.contrato.modalidade == 'comodato_variavel' and parcela.contrato.tarifa_kwh and parcela.geracao_kwh is None:
        raise ValueError('Registre a leitura em kWh antes do recebimento.')
    parcela.versao += 1
    db.session.add(RecebimentoFinanceiro(parcela_id=parcela.id, valor=valor,
        data_pagamento=data, criado_por=current_user.id, desconto=desconto))
    registrar_evento(parcela, 'recebimento', f'Recebimento: {valor:.2f}. Data: {data:%d/%m/%Y}.')


def registrar_evento(parcela, acao, detalhe):
    db.session.add(EventoFinanceiro(parcela_id=parcela.id, usuario_id=current_user.id,
        acao=acao, detalhe=detalhe))


def ordem_vencimento(parcela):
    return parcela.vencimento, parcela.numero


def parcelas_seguintes(parcela):
    return sorted((p for p in parcela.contrato.parcelas
                   if not p.recebimentos and ordem_vencimento(p) > ordem_vencimento(parcela)),
                  key=ordem_vencimento)


def agrupar_meses_sem_cobranca(eventos):
    agrupados = {}
    for evento in eventos:
        if evento.acao != 'mes_sem_cobranca':
            continue
        registro = re.search(r'Sem cobrança no vencimento de (\d{2}/\d{2}/\d{4})\. .*?Motivo: (.*)\.$',
                             evento.detalhe, re.DOTALL)
        vencimento, motivo = registro.groups() if registro else ('', evento.detalhe)
        agrupados.setdefault(evento.parcela_id, []).append(dict(vencimento=vencimento, motivo=motivo))
    return agrupados


@bp.route('/parcelas/<int:parcela_id>/mes-sem-cobranca', methods=['GET', 'POST'])
@acesso('apurar')
def mes_sem_cobranca(parcela_id):
    parcela = db.get_or_404(ParcelaFinanceira, parcela_id)
    contrato = parcela.contrato
    if contrato.modalidade != 'comodato_fixo':
        abort(404)
    afetadas = sorted((p for p in contrato.parcelas if ordem_vencimento(p) >= ordem_vencimento(parcela)),
                      key=ordem_vencimento)
    versoes = ','.join(f'{p.id}:{p.versao}' for p in afetadas)
    calendario = []
    bloqueio = None
    if any(p.recebimentos for p in afetadas):
        bloqueio = 'O calendário inclui uma parcela já paga. Confira os recebimentos antes de reagendar.'
    else:
        try:
            calendario = [(p, adiar_vencimento_mensal(p.vencimento, contrato.primeiro_vencimento))
                          for p in afetadas]
            datas = [nova_data for _, nova_data in calendario]
            if datas != sorted(datas):
                bloqueio = 'Confira a ordem dos vencimentos antes de reagendar.'
        except ValueError:
            bloqueio = 'Não há datas válidas para adiar este calendário em um mês.'

    if request.method == 'POST':
        try:
            if bloqueio:
                raise ValueError(bloqueio)
            if request.form.get('versoes') != versoes:
                raise ValueError('O calendário mudou. Confira os vencimentos novamente.')
            motivo = request.form.get('motivo', '').strip()
            if not motivo or len(motivo) > 500:
                raise ValueError('Informe o motivo do mês sem cobrança em até 500 caracteres.')
            for item, nova_data in calendario:
                anterior = item.vencimento
                item.vencimento = nova_data
                item.versao += 1
                if item is parcela:
                    registrar_evento(item, 'mes_sem_cobranca',
                        f'Sem cobrança no vencimento de {anterior:%d/%m/%Y}. '
                        f'Parcela {item.numero} reagendada para {nova_data:%d/%m/%Y}. Motivo: {motivo}.')
                else:
                    registrar_evento(item, 'dados_parcela',
                        f'Vencimento de {anterior:%d/%m/%Y} reagendado para {nova_data:%d/%m/%Y} '
                        f'devido ao mês sem cobrança da parcela {parcela.numero}.')
            db.session.commit()
            flash('Mês sem cobrança registrado. O calendário foi adiado em um mês.', 'success')
            return redirect(url_for('financeiro.lancamentos', contrato_id=contrato.id))
        except (ValueError, StaleDataError) as erro:
            db.session.rollback()
            flash(str(erro) if isinstance(erro, ValueError) else 'O calendário mudou. Confira os vencimentos novamente.', 'danger')
            return redirect(url_for('financeiro.mes_sem_cobranca', parcela_id=parcela_id))

    return render_template('financeiro/mes_sem_cobranca.html', **navegacao_parcela(parcela.contrato, parcela),
                           parcela=parcela, calendario=calendario,
                           bloqueio=bloqueio, versoes=versoes)


def incorporar_saldo_na_seguinte(parcela, seguinte, valor):
    saldo = parcela.valor_real - valor
    valor_anterior = seguinte.valor_real
    seguinte.valor_real = dinheiro(str(valor_anterior + saldo))
    previsao_transferida = min(parcela.previsao, saldo)
    seguinte.previsao = dinheiro(str(seguinte.previsao + previsao_transferida))
    parcela.valor_real = valor
    parcela.previsao -= previsao_transferida
    seguinte.versao += 1
    registrar_evento(parcela, 'saldo_transferido',
        f'Saldo de {saldo:.2f} incorporado à parcela {seguinte.numero}.')
    registrar_evento(seguinte, 'saldo_transferido',
        f'Saldo de {saldo:.2f} recebido da parcela {parcela.numero}. '
        f'Valor alterado de {valor_anterior:.2f} para {seguinte.valor_real:.2f}.')


def reagendar_pagamento(parcela, valor, data, vencimento_saldo=None):
    seguintes = parcelas_seguintes(parcela)
    datas = {}
    for seguinte in seguintes:
        campo = f'vencimento_{seguinte.id}'
        if campo not in request.form:
            continue
        if request.form.get(f'versao_{seguinte.id}') != str(seguinte.versao):
            raise ValueError('O calendário foi alterado. Abra o pagamento novamente.')
        datas[seguinte.id] = data_valida(request.form[campo])
    ids_enviados = {campo for campo in request.form if campo.startswith('vencimento_') and campo != 'vencimento_saldo'}
    if ids_enviados != {f'vencimento_{id_parcela}' for id_parcela in datas}:
        raise ValueError('O calendário foi alterado. Abra o pagamento novamente.')
    revisadas = [datas.get(p.id, p.vencimento) for p in seguintes]
    alteradas = [datas[p.id] for p in seguintes if p.id in datas and datas[p.id] != p.vencimento]
    if alteradas:
        if revisadas != sorted(revisadas) or min(alteradas) <= data:
            raise ValueError('Informe vencimentos em ordem e posteriores à data do pagamento.')
    for seguinte in seguintes:
        nova_data = datas.get(seguinte.id, seguinte.vencimento)
        if nova_data != seguinte.vencimento:
            registrar_evento(seguinte, 'dados_parcela',
                f'Vencimento alterado de {seguinte.vencimento:%d/%m/%Y} para {nova_data:%d/%m/%Y} no pagamento da parcela {parcela.numero}.')
            seguinte.vencimento = nova_data
            seguinte.versao += 1

    saldo = parcela.valor_real - valor
    if not saldo:
        return
    vencimento = vencimento_saldo or data_valida(request.form.get('vencimento_saldo'))
    transferir_saldo_para_fim(parcela, valor, data, vencimento)


def transferir_saldo_para_fim(parcela, valor, data, vencimento):
    saldo = parcela.valor_real - valor
    contrato = parcela.contrato
    if vencimento <= max(data, *(p.vencimento for p in contrato.parcelas)):
        raise ValueError('O vencimento do saldo deve ser posterior ao último vencimento e ao pagamento.')
    numero = max(p.numero for p in contrato.parcelas) + 1
    previsao_transferida = min(parcela.previsao, saldo)
    nova = ParcelaFinanceira(numero=numero, vencimento=vencimento, previsao=previsao_transferida, valor_real=saldo)
    contrato.parcelas.append(nova)
    contrato.quantidade_parcelas = len(contrato.parcelas)
    parcela.valor_real = valor
    parcela.previsao -= previsao_transferida
    db.session.flush()
    registrar_evento(parcela, 'saldo_transferido', detalhe_saldo_enviado(nova))
    registrar_evento(nova, 'saldo_transferido', detalhe_saldo_recebido(parcela, nova))


def detalhe_saldo_enviado(saldo):
    return (f'Saldo de {saldo.valor_real:.2f} transferido para a parcela {saldo.numero}, '
            f'com vencimento em {saldo.vencimento:%d/%m/%Y}.')


def detalhe_saldo_recebido(origem, saldo):
    return f'Saldo de {saldo.valor_real:.2f} transferido da parcela {origem.numero}.'


def saldos_revogaveis(origem):
    candidatos = {p.id: p for p in parcelas_seguintes(origem)
                  if p.versao == 1 and p.valor_real is not None and p.valor_real > 0}
    if not candidatos:
        return []
    eventos = EventoFinanceiro.query.filter(
        EventoFinanceiro.parcela_id.in_([origem.id, *candidatos]),
        EventoFinanceiro.acao == 'saldo_transferido',
    ).all()
    enviados = {e.detalhe for e in eventos if e.parcela_id == origem.id}
    return [candidatos[e.parcela_id] for e in eventos if e.parcela_id in candidatos
            and e.detalhe == detalhe_saldo_recebido(origem, candidatos[e.parcela_id])
            and detalhe_saldo_enviado(candidatos[e.parcela_id]) in enviados]


def revogar_saldo_transferido(origem, valor):
    opcoes = [p for p in saldos_revogaveis(origem) if p.valor_real == valor]
    if len(opcoes) != 1:
        raise ValueError('A diferença não corresponde a uma única parcela de saldo em aberto e sem alterações. Confira o contrato.')
    saldo = opcoes[0]
    if request.form.get('revogar_saldo') != f'{saldo.id}:{saldo.versao}':
        raise ValueError('Confirme a revogação da parcela de saldo antes de salvar.')

    origem.valor_real = dinheiro(str(origem.valor_real + saldo.valor_real))
    origem.previsao = dinheiro(str(origem.previsao + saldo.previsao))
    registrar_evento(origem, 'saldo_revogado',
        f'Parcela de saldo {saldo.numero} revogada: {valor:.2f}. Vencimento anterior: {saldo.vencimento:%d/%m/%Y}.')
    for evento in EventoFinanceiro.query.filter_by(parcela_id=saldo.id):
        evento.parcela_id = origem.id
        if evento.acao != 'acordo_contrato':
            evento.detalhe = f'Parcela revogada {saldo.numero} · {evento.detalhe}'
    origem.contrato.parcelas.remove(saldo)
    origem.contrato.quantidade_parcelas = len(origem.contrato.parcelas)
    db.session.delete(saldo)


@bp.post('/parcelas/<int:parcela_id>/cancelar-desconto')
@acesso('apurar')
def cancelar_desconto(parcela_id):
    return cancelar_ajuste(parcela_id, 'desconto')


@bp.post('/parcelas/<int:parcela_id>/cancelar-juros')
@acesso('apurar')
def cancelar_juros(parcela_id):
    return cancelar_ajuste(parcela_id, 'juros')


def cancelar_ajuste(parcela_id, tipo):
    parcela = db.get_or_404(ParcelaFinanceira, parcela_id)
    contrato_id = parcela.contrato_id
    try:
        validar_versao(parcela)
        ajuste = parcela.juros if tipo == 'juros' else parcela.desconto_concedido
        if parcela.recebimentos or parcela.valor_real is None or not ajuste:
            raise ValueError('Confira se a parcela está em aberto e possui esse ajuste.')
        motivo = request.form.get('motivo', '').strip()
        if not motivo or len(motivo) > 500:
            raise ValueError('Informe o motivo do cancelamento em até 500 caracteres.')
        brl = current_app.jinja_env.filters['brl']
        anterior = parcela.valor_real
        if tipo == 'juros':
            if anterior <= ajuste:
                raise ValueError('O cancelamento deixaria a parcela sem valor positivo. Revise os ajustes.')
            parcela.valor_real = anterior - ajuste
            parcela.juros = 0
            descricao = f'Juros de {brl(ajuste)} cancelados'
        else:
            parcela.valor_real = dinheiro(str(anterior + ajuste))
            parcela.desconto_concedido = 0
            descricao = f'Desconto de {brl(ajuste)} cancelado'
        parcela.versao += 1
        mensagem = (f'{descricao} na parcela {parcela.numero}. '
                    f'O valor passou de {brl(anterior)} para {brl(parcela.valor_real)}.')
        registrar_evento(parcela, f'cancelar_{tipo}', f'{mensagem} Motivo: {motivo}')
        db.session.commit()
        session[f'ajuste_contrato_{contrato_id}'] = mensagem
    except (ValueError, IntegrityError, StaleDataError) as erro:
        db.session.rollback()
        flash(str(erro) if isinstance(erro, ValueError) else 'O saldo mudou. Confira a parcela.', 'danger')
    return redirect(url_for('financeiro.lancamentos', contrato_id=contrato_id))


@bp.route('/contratos/<int:contrato_id>/ajustar/<tipo>', methods=['GET', 'POST'])
@acesso('apurar')
def ajustar_saldo(contrato_id, tipo):
    parcela_id = request.args.get('parcela_id', type=int)
    if tipo not in ('desconto', 'juros') or parcela_id is None:
        abort(404)
    parcela = db.get_or_404(ParcelaFinanceira, parcela_id)
    if parcela.contrato_id != contrato_id:
        abort(404)
    ajustavel = not parcela.recebimentos and parcela.valor_real is not None and parcela.valor_real > 0
    desconto = tipo == 'desconto'
    if request.method == 'POST':
        try:
            validar_versao(parcela)
            if not ajustavel:
                raise ValueError('Escolha uma parcela em aberto com valor definido.')
            unidade = request.form.get('unidade', 'reais')
            if unidade not in ('reais', 'percentual'):
                raise ValueError('Escolha se o ajuste será em reais ou em percentual.')
            try:
                valor = dinheiro(request.form.get('valor'))
            except ValueError:
                if unidade == 'percentual':
                    raise ValueError('Informe um percentual positivo com até duas casas decimais.') from None
                raise
            anterior = parcela.valor_real
            criterio = ''
            if unidade == 'percentual':
                if desconto and valor >= 100:
                    raise ValueError('Informe um desconto percentual menor que 100%.')
                criterio = f' ({valor:.2f}% sobre o valor da parcela)'
                valor = (anterior * valor / 100).quantize(Decimal('.01'), rounding=ROUND_HALF_UP)
            motivo = request.form.get('motivo', '').strip()
            if valor <= 0 or not motivo or len(motivo) > 500:
                raise ValueError('Informe um ajuste de pelo menos R$ 0,01 e o motivo em até 500 caracteres.')
            if desconto:
                if valor >= anterior:
                    raise ValueError('Informe um desconto menor que o valor da parcela.')
                parcela.desconto_concedido = dinheiro(str(parcela.desconto_concedido + valor))
                parcela.valor_real = anterior - valor
            else:
                parcela.juros = dinheiro(str(parcela.juros + valor))
                parcela.valor_real = dinheiro(str(anterior + valor))
            parcela.versao += 1
            registrar_evento(parcela, f'ajuste_{tipo}',
                f'{"Desconto" if desconto else "Juros"} de {valor:.2f}{criterio}. '
                f'Valor da parcela de {anterior:.2f} para {parcela.valor_real:.2f}. Motivo: {motivo}.')
            brl = current_app.jinja_env.filters['brl']
            acao = 'Desconto aplicado' if desconto else 'Juros acrescentados'
            confirmacao = (f'{acao} na parcela {parcela.numero} ({brl(valor)}). '
                           f'O valor passou de {brl(anterior)} para {brl(parcela.valor_real)}.')
            db.session.commit()
            session[f'ajuste_contrato_{contrato_id}'] = confirmacao
            return redirect(url_for('financeiro.lancamentos', contrato_id=contrato_id))
        except (ValueError, IntegrityError, StaleDataError) as erro:
            db.session.rollback()
            flash(str(erro) if isinstance(erro, ValueError) else 'O saldo mudou. Confira o contrato e tente novamente.', 'danger')
            return redirect(url_for('financeiro.ajustar_saldo', contrato_id=contrato_id,
                                    tipo=tipo, parcela_id=parcela_id))
    return render_template('financeiro/ajustar_saldo.html', **navegacao_parcela(parcela.contrato, parcela),
                           parcela=parcela, ajustavel=ajustavel,
                           desconto=desconto)


def navegacao_parcela(contrato, parcela=None):
    abertas = sorted((p for p in contrato.parcelas if not p.recebimentos), key=ordem_vencimento)
    if parcela is None:
        origem = request.args.get('parcela_id', type=int)
        parcela = next((p for p in abertas if p.id == origem), abertas[0] if abertas else None)
    if contrato.modalidade == 'comodato_variavel':
        abertas = []
    return dict(p=parcela, parcelas_edicao=abertas,
                pode_quitar=len(abertas) > 1 and all(p.valor_real is not None for p in abertas),
                pode_renegociar=any(p.valor_real is not None and p.valor_real > 0 for p in abertas))


@bp.route('/contratos/<int:contrato_id>/quitar', methods=['GET', 'POST'])
@acesso('receber')
def quitar(contrato_id):
    contrato = db.get_or_404(ContratoFinanceiro, contrato_id)
    abertas = sorted((p for p in contrato.parcelas if not p.recebimentos), key=ordem_vencimento)
    versoes = ','.join(f'{p.id}:{p.versao}' for p in abertas)
    antecipar = request.args.get('antecipar') == '1'
    sem_medicao = []
    if contrato.modalidade == 'comodato_variavel':
        sem_medicao = [p for p in abertas if p.valor_real is None]
        abertas = [p for p in abertas if p.valor_real is not None]
    pendente = any(p.valor_real is None for p in abertas)
    total = resumo(abertas)['aberto']
    if request.method == 'POST':
        try:
            if not abertas or pendente or versoes != request.form.get('versoes'):
                raise ValueError('Existem parcelas sem valor final ou o saldo mudou. Confira antes de confirmar.')
            data = data_valida(request.form.get('data_pagamento'))
            if data > hoje_local():
                raise ValueError('A data de pagamento não pode estar no futuro.')
            informado = request.form.get('valor', '').strip()
            if antecipar and (not informado or request.form.get('quitar_com_desconto') == '1'):
                raise ValueError('Informe o valor da antecipação sem desconto.')
            valor = dinheiro(informado) if informado else total
            if valor > total:
                raise ValueError('O valor recebido excede o saldo em aberto do contrato.')
            if valor == 0 and total != 0:
                raise ValueError('Informe um valor positivo para o recebimento.')
            quitar_com_desconto = request.form.get('quitar_com_desconto') == '1'
            motivo = request.form.get('motivo_diferenca',
                                      request.form.get('motivo_desconto', '') if quitar_com_desconto else '').strip()
            if quitar_com_desconto and valor >= total:
                raise ValueError('Para quitar com desconto, informe um valor menor que o saldo.')
            if valor < total and (not motivo or len(motivo) > 500):
                raise ValueError('Informe o motivo da diferença do pagamento em até 500 caracteres.')
            restante = valor
            if valor < total:
                registrar_evento(abertas[0], 'diferenca_recebimento',
                    f'Pagamento do contrato de {total - valor:.2f} a menos. '
                    f'Saldo anterior: {total:.2f}. Valor recebido: {valor:.2f}. Motivo: {motivo}.')
            for parcela in abertas:
                if restante == 0 and valor != total and not quitar_com_desconto:
                    break
                recebido = min(restante, parcela.valor_real)
                desconto = 0
                if recebido < parcela.valor_real and quitar_com_desconto:
                    desconto = parcela.valor_real - recebido
                    registrar_evento(parcela, 'desconto_quitacao',
                        f'Desconto na quitação: {desconto:.2f}. Motivo: {motivo}.')
                elif recebido < parcela.valor_real:
                    ultimo = max(data, *(p.vencimento for p in contrato.parcelas))
                    try:
                        vencimento = vencimento_mensal(ultimo, 1)
                    except ValueError:
                        raise ValueError('Não há uma data válida para a nova parcela de saldo.') from None
                    reagendar_pagamento(parcela, recebido, data, vencimento_saldo=vencimento)
                registrar_recebimento(parcela, recebido, data, desconto=desconto)
                restante -= recebido
            db.session.commit()
            if quitar_com_desconto:
                mensagem = f'Saldo quitado com desconto de R$ {(total - valor):.2f}.'
            elif valor == total:
                mensagem = 'Saldo do contrato quitado.'
            else:
                mensagem = 'Pagamento registrado. Use Editar parcelas → Ajustar parcelamento para ajustar o saldo restante.'
            if sem_medicao:
                mensagem = 'Pagamento registrado no saldo apurado. As parcelas sem medição continuam em aberto.'
            flash(mensagem, 'success')
            return redirect(url_for('financeiro.lancamentos', contrato_id=contrato.id))
        except (ValueError, IntegrityError, StaleDataError) as erro:
            db.session.rollback()
            flash(str(erro) if isinstance(erro, ValueError) else 'O saldo mudou. Confira as parcelas novamente.', 'danger')
            return redirect(url_for('financeiro.quitar', contrato_id=contrato_id,
                                    parcela_id=request.args.get('parcela_id', type=int), antecipar=1 if antecipar else None))
    return render_template('financeiro/quitar.html', contrato=contrato,
        **navegacao_parcela(contrato), abertas=abertas,
        versoes=versoes, pendente=pendente, total=total, sem_medicao=sem_medicao, antecipar=antecipar)


def calendario_acordo(parcelas):
    return [dict(numero=p.numero, valor=f'{p.valor_real:.2f}', data=p.vencimento.strftime('%d/%m/%Y'),
                 desconto=f'{p.desconto_concedido:.2f}', juros=f'{p.juros:.2f}')
            for p in sorted(parcelas, key=ordem_vencimento)]


@bp.get('/contratos/<int:contrato_id>/renegociacoes')
@acesso('consultar')
def historico_renegociacoes(contrato_id):
    contrato = db.get_or_404(ContratoFinanceiro, contrato_id)
    eventos = EventoFinanceiro.query.join(ParcelaFinanceira).options(joinedload(EventoFinanceiro.autor)).filter(
        ParcelaFinanceira.contrato_id == contrato_id,
        EventoFinanceiro.acao.in_(('acordo_contrato', 'renegociacao'))
    ).order_by(EventoFinanceiro.id.desc()).all()
    acordos = [(e, json.loads(e.detalhe)) for e in eventos if e.acao == 'acordo_contrato']
    antigos = [e for e in eventos if e.acao == 'renegociacao']
    return render_template('financeiro/renegociacoes.html', contrato=contrato, acordos=acordos,
                           antigos=antigos, decimal=Decimal)


@bp.route('/contratos/<int:contrato_id>/renegociar', methods=['GET', 'POST'])
@acesso('apurar')
def renegociar(contrato_id):
    contrato = db.get_or_404(ContratoFinanceiro, contrato_id)
    todas = sorted((p for p in contrato.parcelas if not p.recebimentos), key=ordem_vencimento)
    versoes = ','.join(f'{p.id}:{p.versao}' for p in todas)
    ids = request.form.getlist('selecionadas')
    marcadas = set(ids)
    abertas = [p for p in todas if str(p.id) in marcadas and p.valor_real is not None and p.valor_real > 0]
    def selecionar(erro=None):
        return render_template('financeiro/selecionar_parcelas.html', contrato=contrato,
        **navegacao_parcela(contrato),
                               todas=todas, versoes=versoes, erro=erro), 400 if erro else 200

    if request.method == 'GET':
        return selecionar()
    if versoes != request.form.get('versoes'):
        return selecionar('O calendário mudou. Confira os valores e selecione novamente.')
    if request.form.get('etapa') == 'datas' and contrato.modalidade == 'comodato_variavel':
        motivo = request.form.get('motivo', '').strip()
        if not motivo or len(motivo) > 500:
            return selecionar('Informe o motivo da mudança em até 500 caracteres.')
        try:
            mudancas = []
            for p in todas:
                campo = f'data_{p.id}'
                if p.valor_real is None and campo in request.form:
                    nova = data_valida(request.form[campo])
                    if nova != p.vencimento:
                        mudancas.append((p, nova))
            if not mudancas:
                return selecionar('Altere pelo menos um vencimento.')
            for p, nova in mudancas:
                registrar_evento(p, 'renegociacao',
                    f'Parcela {p.numero} sem medição. Vencimento de {p.vencimento:%d/%m/%Y} para {nova:%d/%m/%Y}. Motivo: {motivo}')
                p.vencimento = nova
                p.versao += 1
            db.session.commit()
            flash('Vencimentos atualizados.', 'success')
            return redirect(url_for('financeiro.lancamentos', contrato_id=contrato.id))
        except ValueError as erro:
            return selecionar(str(erro))
        except (IntegrityError, StaleDataError):
            db.session.rollback()
            return redirect(url_for('financeiro.renegociar', contrato_id=contrato_id,
                                    parcela_id=request.args.get('parcela_id', type=int)))
    if not abertas or len(abertas) != len(ids):
        return selecionar('Selecione parcelas em aberto com valor positivo já definido.')
    total = resumo(abertas)['aberto']
    exclusoes = request.form.getlist('removidas')
    excluir = set(exclusoes)
    if len(excluir) != len(exclusoes) or not excluir.issubset(marcadas) or excluir == marcadas:
        return selecionar('Escolha parcelas em aberto e mantenha ao menos uma para receber o saldo.')
    mantidas = [p for p in abertas if str(p.id) not in excluir]
    removidas = [p for p in abertas if str(p.id) in excluir]
    motivo = request.form.get('motivo', '').strip()
    if request.form.get('etapa') != 'selecionar':
        valores = request.form.getlist('valor')
        datas = request.form.getlist('vencimento')
        try:
            if len(valores) != len(datas) or not len(mantidas) <= len(valores) <= max(len(abertas), 600):
                raise ValueError('Informe valores e vencimentos para pelo menos uma parcela.')
            if not motivo or len(motivo) > 500:
                raise ValueError('Informe o motivo da renegociação em até 500 caracteres.')
            valores = [dinheiro(valor) for valor in valores]
            datas = [data_valida(data) for data in datas]
            if sum(valores) != total or any(valor <= 0 for valor in valores):
                raise ValueError('Use valores positivos cuja soma seja igual ao saldo selecionado.')
            if datas != sorted(datas):
                raise ValueError('Informe os vencimentos em ordem.')
            if not removidas and list(zip(valores, datas)) == [(p.valor_real, p.vencimento) for p in abertas]:
                raise ValueError('Altere o calendário ou os valores antes de salvar.')
            acordo = dict(motivo=motivo, antes=calendario_acordo(abertas), saldo=f'{total:.2f}',
                          quantidade_antes=len(contrato.parcelas))
            for p, valor, data in zip(mantidas, valores, datas):
                registrar_evento(p, 'parcela_renegociada',
                    f'Valor de {p.valor_real:.2f} para {valor:.2f}. Vencimento de {p.vencimento:%d/%m/%Y} para {data:%d/%m/%Y}.')
                p.valor_real = valor
                p.vencimento = data
                p.versao += 1
            if removidas:
                destino = mantidas[-1]
                for anterior in removidas:
                    registrar_evento(destino, 'parcela_renegociada',
                        f'Parcela {anterior.numero} incorporada ao novo calendário. Valor anterior: {anterior.valor_real:.2f}. '
                        f'Vencimento anterior: {anterior.vencimento:%d/%m/%Y}. '
                        f'NF {anterior.nota_kit or "—"}. Observação: {anterior.observacao or "—"}.')
                    eventos = EventoFinanceiro.query.filter_by(parcela_id=anterior.id).all()
                    for evento in eventos:
                        evento.parcela_id = destino.id
                        if evento.acao != 'acordo_contrato':
                            evento.detalhe = f'Parcela original {anterior.numero} · {evento.detalhe}'
                    destino.previsao += anterior.previsao
                    destino.desconto_concedido += anterior.desconto_concedido
                    destino.juros += anterior.juros
                    db.session.delete(anterior)
            numero = max(p.numero for p in contrato.parcelas)
            novas = []
            for valor, data in zip(valores[len(mantidas):], datas[len(mantidas):]):
                numero += 1
                nova = ParcelaFinanceira(numero=numero, vencimento=data, previsao=Decimal('0.00'), valor_real=valor)
                contrato.parcelas.append(nova)
                novas.append(nova)
            contrato.quantidade_parcelas = len(contrato.parcelas) - len(removidas)
            db.session.flush()
            for p in novas:
                registrar_evento(p, 'parcela_renegociada', f'Parcela incluída na renegociação. Valor {p.valor_real:.2f}. Vencimento {p.vencimento:%d/%m/%Y}.')
            acordo.update(depois=calendario_acordo(mantidas + novas),
                          quantidade_depois=contrato.quantidade_parcelas)
            registrar_evento(mantidas[0], 'acordo_contrato', json.dumps(acordo, ensure_ascii=False))
            db.session.commit()
            flash('Renegociação registrada.', 'success')
            return redirect(url_for('financeiro.lancamentos', contrato_id=contrato_id))
        except ValueError as erro:
            return selecionar(str(erro))
        except (IntegrityError, StaleDataError):
            db.session.rollback()
            flash('O calendário mudou. Confira as parcelas antes de tentar novamente.', 'danger')
            return redirect(url_for('financeiro.renegociar', contrato_id=contrato_id,
                                    parcela_id=request.args.get('parcela_id', type=int)))
    return selecionar()


TOTAIS_GERAIS = (
    ('contratado', 'Valor total de contratos'),
    ('recebido', 'Valor total recebido'),
    ('aberto', 'Valor total a receber'),
    ('atrasado', 'Valor total em atraso'),
)


def valor_contrato_relatorio(contrato):
    if contrato.modalidade == 'comodato_variavel':
        estimativa = projecao_variavel(contrato)
        if estimativa:
            return estimativa['total']
        return sum((p.valor_real for p in contrato.parcelas if p.valor_real is not None), Decimal('0.00'))
    return resumo_contrato(contrato)['total']


def totais_relatorio(parcelas, pagamentos=()):
    totais = resumo(parcelas)
    totais['recebido'] = sum((r.valor for p in pagamentos for r in p.recebimentos), Decimal('0.00'))
    contratos = {p.contrato_id: p.contrato for grupo in (parcelas, pagamentos) for p in grupo}
    totais['inclui_estimativa'] = any(
        c.modalidade == 'comodato_variavel' and any(p.valor_real is None for p in c.parcelas)
        for c in contratos.values()
    )
    valores = [valor_contrato_relatorio(c) for c in contratos.values()]
    definidos = [valor for valor in valores if valor is not None]
    totais['contratado'] = sum(definidos, Decimal('0.00')) if definidos else None
    return totais


def agrupar_clientes_relatorio(parcelas):
    grupos = {}
    for parcela in parcelas:
        contrato = parcela.contrato
        chave = ('cliente_id', contrato.cliente_id) if contrato.cliente_id else ('cliente_legado', contrato.cliente)
        grupos.setdefault(chave, []).append(parcela)
    clientes = []
    for (campo, valor), lancamentos in grupos.items():
        contrato = lancamentos[0].contrato
        clientes.append(dict(
            nome=contrato.nome_cliente,
            documento=contrato.cadastro_cliente.documento if contrato.cadastro_cliente else None,
            selecao={campo: valor}, quantidade=len(lancamentos),
        ))
    return sorted(clientes, key=lambda item: (
        normalizar_busca(item['nome']), item['documento'] or '', str(item['selecao'])
    ))


def parcelas_relatorio(args):
    return [p for p in filtros(args, carregar_relacoes=True) if p.valor_real is not None]


COLUNAS_VARIAVEL = ['Cliente', 'Contrato', 'Parcelas sem medição', 'Estimativa mensal',
                    'Saldo futuro estimado', 'Saldo apurado em aberto', 'A receber estimado até o fim',
                    'Projeção atualizada', 'Previsto acumulado', 'Realizado acumulado',
                    'Recebido', 'Em atraso', 'Saldo futuro original', 'Variação (%)']


INDICADORES_COMODATO = (
    ('previsto', 'Previsto para os meses medidos'), ('realizado', 'Apurado pela geração'),
    ('recebido', 'Recebido'), ('atraso', 'Em atraso'),
    ('desempenho', 'Realizado sobre o previsto'), ('reducao', 'Índice de redução (+) ou aumento (−)'),
    ('indice', 'Índice de variação'), ('original', 'Saldo futuro original'),
    ('futuro', 'Saldo futuro ajustado'), ('saldo', 'A receber (em aberto + projeção)'),
    ('inicial', 'Previsão inicial'), ('total', 'Projeção atualizada'), ('diferenca', 'Variação da receita prevista (R$)'),
    ('pendente', 'Apurado em aberto'), ('ajustes', 'Ajustes financeiros'),
    ('media_kwh', 'Geração média (kWh)'),
)


TOTAIS_VARIAVEL = (
    ('inicial', 'Previsão inicial'), ('contratado', 'Projeção atualizada'),
    ('recebido', 'Recebido'), ('aberto', 'A receber (projetado)'),
    ('atrasado', 'Em atraso'),
)


class ParcelaNaCompetencia:
    """Leitura sem alterar os registros da sessão. Vencimento aproxima a competência da medição."""
    def __init__(self, parcela, corte):
        self.origem = parcela
        self.recebimentos = [r for r in parcela.recebimentos if r.data_pagamento <= corte]
        if parcela.vencimento > corte and not self.recebimentos:
            self.valor_real = self.geracao_kwh = None
            self.juros = self.desconto_concedido = Decimal('0')
        self.desconto = (self.desconto_concedido or 0) + sum(r.desconto or 0 for r in self.recebimentos)

    def __getattr__(self, campo):
        return getattr(self.origem, campo)


def relatorio_variavel(args):
    fim = data_valida(args['fim']) if args.get('competencia') else None
    corte = min(fim, hoje_local()) if fim else None
    modelo = nomes_modalidades()['comodato_variavel']
    escopo = dict(args, tipo='cobrancas')
    if corte:
        escopo.update(inicio='', fim='', situacao='')
    registros = filtros(escopo, carregar_relacoes=True)
    baixas = [] if corte else parcelas_relatorio(dict(args, tipo='recebimentos'))
    contratos = {p.contrato_id: p.contrato for p in registros + baixas}
    por_modelo = bool(args.get('cliente_id') or args.get('cliente_legado'))
    itens, detalhes, grupos, estimativas = [], [], {}, []
    tipo = args.get('tipo', 'cobrancas')
    inicio = data_valida(args['inicio']) if corte else None
    status = args.get('situacao')
    if not corte:
        detalhes = baixas if tipo == 'recebimentos' else [
            p for p in registros if p.valor_real is not None and (tipo != 'a_receber' or not p.recebimentos)]
    for c in contratos.values():
        ps = c.parcelas
        if corte:
            ps = [ParcelaNaCompetencia(p, corte) for p in ps]
            if not any(p.vencimento <= fim or p.recebimentos for p in ps):
                continue
            def corresponde(p):
                st = situacao(p, corte)
                return not status or status in (st, SITUACOES_RELATORIO.get(st))
            if status and not any(corresponde(p) and inicio <= p.vencimento <= corte for p in ps):
                continue
            for p in ps:
                if p.valor_real is None or not corresponde(p):
                    continue
                if tipo == 'recebimentos':
                    if any(inicio <= r.data_pagamento for r in p.recebimentos):
                        detalhes.append(p)
                elif inicio <= p.vencimento <= corte and (tipo != 'a_receber' or not p.recebimentos):
                    detalhes.append(p)
        e = projecao_variavel(c, corte, ps)
        if e is None:
            continue
        e.update(parcelas=ps, corte=corte)
        itens.append((c, e))
        chave = 'modelo' if por_modelo else (c.cliente_id or c.cliente)
        nome = modelo if por_modelo else c.nome_cliente
        grupos.setdefault(chave, (nome, []))[1].append(e)
        estimativas.append([c.nome_cliente, c.codigo, e['restantes'], e['mensal'], e['futuro'],
                            e['pendente'], e['saldo'], e['total'], e['previsto'], e['realizado'],
                            e['recebido'], e['atraso'], e['original'], e['indice']])

    def somar(dados):
        def soma(k):
            return sum((e[k] for e in dados), Decimal('0.00'))
        return dict(contratado=soma('total'), recebido=soma('recebido'), aberto=soma('saldo'),
                    atrasado=soma('atraso'), pendente=soma('pendente'), futuro=soma('futuro'),
                    inicial=soma('inicial'), diferenca=soma('diferenca'), ajustes=soma('ajustes'))
    totais = somar([e for _, e in itens])
    totais.update(desempenhos=itens, estimativas=estimativas, corte=corte,
                  por_contrato={c.id: e['total'] for c, e in itens})
    linhas = [(nome, somar(dados)) for nome, dados in sorted(grupos.values(), key=lambda g: g[0])]
    return detalhes, linhas, totais, por_modelo


def dados_relatorio(args, *, incluir_analise_excel=False):
    if args.get('quadro') == 'comodato_variavel':
        return relatorio_variavel(args)
    # A consulta detalhada pode mostrar apenas pagamentos. Os indicadores
    # continuam usando vencimento para vendas e saldo, e data de baixa para o recebido.
    selecionadas = filtros(dict(args, tipo='cobrancas'), carregar_relacoes=True)
    vencimentos = [p for p in selecionadas if p.valor_real is not None]
    baixas = parcelas_relatorio(dict(args, tipo='recebimentos')) if (
        args.get('inicio') or args.get('fim')
    ) else [p for p in vencimentos if p.recebimentos]
    detalhes = vencimentos
    if args.get('tipo') == 'recebimentos':
        detalhes = baixas
    elif args.get('tipo') == 'a_receber':
        detalhes = [p for p in vencimentos if not p.recebimentos]
    por_modelo = args.get('quadro') == 'completo' or bool(args.get('cliente_id') or args.get('cliente_legado'))
    modelos = nomes_modelos()
    grupos = {}
    for lista, campo in ((selecionadas, 'vendas'), (baixas, 'pagamentos')):
        for p in lista:
            c = p.contrato
            if por_modelo:
                chave = MODELOS_LEGADOS.get(c.modalidade, c.modalidade)
                nome = modelos.get(chave, chave)
            else:
                chave = (c.cliente_id, None if c.cliente_id else c.cliente)
                nome = c.nome_cliente
            grupo = grupos.setdefault(chave, dict(nome=nome, vendas=[], pagamentos=[]))
            grupo[campo].append(p)

    linhas = [(g['nome'], totais_relatorio(g['vendas'], g['pagamentos']))
              for g in sorted(grupos.values(), key=lambda g: normalizar_busca(g['nome']))]
    totais = totais_relatorio(selecionadas, baixas)
    contratos = {p.contrato_id: p.contrato for grupo in (selecionadas, baixas) for p in grupo}
    if args.get('quadro') != 'comodatos':
        totais.update(desempenhos=[], estimativas=[])
        return detalhes, linhas, totais, por_modelo
    com_vencimento = {p.contrato_id for p in selecionadas}
    clientes = {(c.cliente_id, None if c.cliente_id else c.cliente) for c in contratos.values()}
    consulta_individual = len(clientes) == 1 and any(
        str(args.get(campo) or '').strip()
        for campo in ('cliente_id', 'cliente_legado', 'contrato_id', 'contrato', 'busca')
    )
    totais['desempenhos'] = []
    estimativas = []
    for contrato in contratos.values():
        e = projecao_variavel(contrato)
        if e:
            if consulta_individual or incluir_analise_excel:
                e['reducao'] = -e['indice'] if e['indice'] is not None else None
                totais['desempenhos'].append((contrato, e))
            if contrato.id not in com_vencimento:
                continue
            estimativas.append([contrato.nome_cliente, contrato.codigo, e['restantes'], e['mensal'],
                                e['futuro'], e['pendente'], e['saldo'], e['total'],
                                e['previsto'], e['realizado'], e['recebido'], e['atraso'],
                                e['original'], e['indice']])
    totais['estimativas'] = estimativas
    return detalhes, linhas, totais, por_modelo


def clientes_do_relatorio_geral(busca=''):
    clientes = ClienteFinanceiro.query.with_entities(ClienteFinanceiro.id, ClienteFinanceiro.nome, ClienteFinanceiro.documento).all()
    nomes_cadastrados = {chave_cliente(cliente.nome) for cliente in clientes}
    termo = normalizar_busca(busca.strip())
    documento = termo.translate(str.maketrans('', '', './- '))
    itens = [dict(nome=c.nome, selecao={'cliente_id': c.id}) for c in clientes
             if termo in normalizar_busca(c.nome) or (documento.isdigit() and documento in (c.documento or ''))]
    legados = db.session.query(ContratoFinanceiro.cliente).filter(ContratoFinanceiro.cliente_id.is_(None)).distinct()
    itens.extend(dict(nome=nome, selecao={'cliente_legado': nome}) for nome, in legados
                 if chave_cliente(nome) not in nomes_cadastrados and termo in normalizar_busca(nome))
    return sorted(itens, key=lambda item: (normalizar_busca(item['nome']), item['nome']))


def visao_do_relatorio(args):
    return args.get('visao') or ('resumo' if args.get('quadro') == 'completo' else '')


@bp.get('/relatorios')
@acesso('relatorios')
def relatorios():
    campos = ('quadro', 'competencia', 'cliente_id', 'cliente_legado', 'contrato', 'contrato_id', 'modalidade',
              'fornecedor', 'busca', 'responsavel_id', 'inicio', 'fim', 'tipo', 'situacao', 'visao', 'escopo', 'pagina')
    relatorio_geral = request.args.get('quadro') == 'completo'
    args = {campo: request.args[campo] for campo in (FILTROS_RELATORIO_GERAL if relatorio_geral else campos)
            if campo in request.args}
    args = periodo_relatorio(args)
    modelo_fixo = args.get('quadro') in ('venda_sistema', 'venda_avulsa', 'manutencao', 'comodato_fixo', 'comodato_variavel')
    if modelo_fixo:
        args.pop('modalidade', None)
    visao = visao_do_relatorio(args)
    if request.endpoint == 'financeiro.painel_relatorios' and not visao:
        visao = args['visao'] = 'resumo'
    sintetico = visao == 'resumo'
    busca_cliente = request.args.get('busca', '').strip()
    if (busca_cliente and not relatorio_geral and not (args.get('cliente_id') or args.get('cliente_legado'))
            and (visao in ('resumo', 'detalhado') or not args.get('quadro'))):
        documento = busca_cliente.translate(str.maketrans('', '', './- '))
        candidatos = ClienteFinanceiro.query.filter(or_(
            contem_busca(ClienteFinanceiro.nome, busca_cliente), ClienteFinanceiro.documento == documento,
        ))
        exatos = [c.id for c in candidatos if normalizar_busca(c.nome) == normalizar_busca(busca_cliente)
                  or c.documento == documento]
        if len(exatos) == 1:
            args['cliente_id'] = str(exatos[0])
    pagina = max(1, request.args.get('pagina', 1, type=int))
    args_lista = {campo: valor for campo, valor in args.items()
                  if campo not in ('cliente_id', 'cliente_legado')}
    cliente_selecionado = bool(args.get('cliente_id') or args.get('cliente_legado'))
    lista_clientes = bool(args.get('quadro')) and not relatorio_geral and not cliente_selecionado and not (
        args.get('contrato') or args.get('contrato_id') or visao in ('resumo', 'detalhado')
        or args.get('tipo') == 'recebimentos'
    )
    if relatorio_geral:
        lista_clientes = False
    projecao = {}
    totais_gerais = None
    linhas_resumo = []
    por_modelo = relatorio_geral
    try:
        parcelas, linhas_resumo, totais_gerais, por_modelo = dados_relatorio(args)
        projecao = {} if totais_gerais.get('corte') else projecao_vencimentos(args)
    except ValueError as erro:
        flash(str(erro), 'danger')
        parcelas = []
    modo_relatorio = visao in ('resumo', 'detalhado')
    clientes_resumo = []
    if relatorio_geral and not sintetico and busca_cliente and not parcelas and request.args.get('imprimir') != '1':
        lista_clientes = True
        args_lista['busca'] = busca_cliente
        clientes_resumo = clientes_do_relatorio_geral(busca_cliente)
    elif lista_clientes and busca_cliente:
        clientes_resumo = agrupar_clientes_relatorio(parcelas)
    por_pagina = 20
    paginas = max(1, (len(clientes_resumo) + por_pagina - 1) // por_pagina)
    pagina = min(pagina, paginas)
    inicio = (pagina - 1) * por_pagina
    titulo_quadro = (QUADROS_FINANCEIROS.get(args.get('quadro')) or
                     QUADROS_ANTIGOS.get(args.get('quadro'), (None,))[0]) if modo_relatorio or relatorio_geral else None
    mostrar_opcoes = not relatorio_geral and (not args.get('quadro') or modo_relatorio)
    cliente_relatorio = db.session.get(ClienteFinanceiro, int(args['cliente_id'])) if (
        args.get('cliente_id', '').isdigit()
    ) else None
    contratos_relatorio = {p.contrato_id: p.contrato for p in parcelas}
    return render_template('financeiro/relatorios.html', parcelas=parcelas,
        situacoes_relatorio={k: v for k, v in SITUACOES_RELATORIO.items() if k != 'Aguardando apuração'},
        modelo_fixo=modelo_fixo,
        mostrar_opcoes=mostrar_opcoes, titulo_quadro=titulo_quadro, relatorio_geral=relatorio_geral,
        sintetico=sintetico, linhas_resumo=linhas_resumo, por_modelo=por_modelo,
        tipo_relatorio=args.get('tipo', 'cobrancas'),
        indicadores_comodato=INDICADORES_COMODATO,
        periodo=args, contratos_relatorio=contratos_relatorio, valor_contrato_relatorio=valor_contrato_relatorio,
        colunas_variavel=COLUNAS_VARIAVEL, indicadores=TOTAIS_GERAIS,
        colunas=TOTAIS_VARIAVEL if args.get('quadro') == 'comodato_variavel' else TOTAIS_GERAIS,
        totais=totais_gerais if totais_gerais is not None else totais_relatorio(parcelas),
        clientes_resumo=clientes_resumo, projecao=projecao,
        lista_clientes=lista_clientes, cliente_selecionado=cliente_selecionado, cliente_relatorio=cliente_relatorio,
        args_lista=args_lista, filtros_exportacao={campo: valor for campo, valor in args.items() if campo != 'pagina'},
        pagina_clientes=pagina, paginas=paginas,
        clientes_pagina=clientes_resumo[inicio:inicio + por_pagina])


@bp.get('/relatorios/painel')
@acesso('relatorios')
def painel_relatorios():
    quadro = request.args.get('quadro', 'completo')
    if quadro == 'completo':
        return redirect(url_for('financeiro.relatorios', **{
            campo: request.args[campo] for campo in FILTROS_RELATORIO_GERAL if campo in request.args and campo != 'quadro'
        }, quadro=quadro))
    if quadro not in QUADROS_FINANCEIROS and quadro not in QUADROS_ANTIGOS:
        abort(404)
    return relatorios()


def projetar_contrato(contrato):
    if not permitido('relatorios'):
        return None
    atual = hoje_local().replace(day=1)
    primeiro = min((p.vencimento for p in contrato.parcelas), default=atual).replace(day=1)
    inicio = max(atual, primeiro)
    meses = projecao_vencimentos({'contrato_id': str(contrato.id), 'quadro': 'completo'}, inicio=inicio)
    return dict(meses=meses, estimativa=projecao_variavel(contrato))


def projecao_vencimentos(args, *, inicio=None):
    if inicio is None:
        inicio = hoje_local().replace(day=1)
    meses = {vencimento_mensal(inicio, i): dict(parcelas=[], vencimentos=[], pagamentos=[], estimado=None)
             for i in range(4)}
    ultimo = max(meses)
    fim = ultimo.replace(day=calendar.monthrange(ultimo.year, ultimo.month)[1])
    escopo = {k: v for k, v in args.items() if k not in ('competencia', 'tipo', 'situacao')}
    escopo.update(inicio=inicio.isoformat(), fim=fim.isoformat())
    estimativas = {}
    for p in filtros(escopo, carregar_relacoes=True):
        grupo = meses[p.vencimento.replace(day=1)]
        grupo['vencimentos'].append(p)
        if p.valor_real is None:
            if p.contrato_id not in estimativas:
                estimativas[p.contrato_id] = projecao_variavel(p.contrato)
            e = estimativas[p.contrato_id]
            if e:
                valor = p.previsao if e['usar_previsao'] else e['por_numero'].get(p.numero, e['mensal'])
                grupo['estimado'] = (grupo['estimado'] or 0) + valor
            continue
        if not p.recebimentos:
            grupo['parcelas'].append(p)
    for p in parcelas_relatorio(dict(escopo, tipo='recebimentos')):
        for mes in {r.data_pagamento.replace(day=1) for r in p.recebimentos}:
            meses[mes]['pagamentos'].append(p)
    for grupo in meses.values():
        grupo.update(totais_relatorio(grupo.pop('vencimentos'), grupo.pop('pagamentos')))
        if args.get('quadro') in ('completo', 'comodato_variavel'):
            grupo['projetado'] = grupo['aberto'] + (grupo['estimado'] or 0)
    return meses


def linhas_projecao(meses):
    colunas = ['Mês', *(nome for _, nome in TOTAIS_GERAIS), 'Vencimento', 'Cliente', 'Contrato', 'Parcela', 'Valor da parcela']
    linhas = []
    projetar = any(g['estimado'] is not None for g in meses.values())
    geral = any('projetado' in g for g in meses.values())
    if projetar:
        colunas.append('A receber (projetado)' if geral else 'Estimativa mensal de comodato variável')
    for mes, grupo in meses.items():
        rotulo = mes.strftime('%m/%Y')
        linhas.append([rotulo, *(grupo[chave] for chave, _ in TOTAIS_GERAIS)])
        if projetar:
            linhas[-1].extend([None] * 5 + [grupo.get('projetado', grupo['estimado'])])
        for p in grupo['parcelas']:
            linhas.append([rotulo, *([None] * len(TOTAIS_GERAIS)), p.vencimento.strftime('%d/%m/%Y'),
                           p.contrato.nome_cliente, p.contrato.codigo, p.numero, p.valor_real] + ([None] if projetar else []))
    return colunas, linhas


@bp.get('/clientes')
@acesso('consultar')
def clientes():
    busca = request.args.get('busca','').strip()
    query = ClienteFinanceiro.query
    if busca:
        query = query.filter(or_(contem_busca(ClienteFinanceiro.nome,busca), contem_busca(ClienteFinanceiro.documento,busca)))
    return render_template('financeiro/clientes.html',clientes=query.order_by(ClienteFinanceiro.nome).all())


@bp.before_request
def limitar_upload_clientes():
    if request.endpoint in ('financeiro.importar_clientes', 'financeiro.importar_lancamentos_cliente',
                            'financeiro.importar_dados'):
        request.max_content_length = LIMITE_ARQUIVO + 1024 * 1024
    if request.endpoint == 'financeiro.importar_dados':
        request.max_form_memory_size = LIMITE_PREVIA_FINANCEIRA + 64 * 1024


@bp.get('/lancamentos/importar/modelo')
@acesso('consultar')
def modelo_importacao():
    if not pode_importar_dados():
        abort(403)
    return send_file(modelo_excel(), as_attachment=True, download_name='modelo_financeiro.xlsx',
                     mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')


@bp.route('/lancamentos/importar', methods=['GET', 'POST'])
@acesso('consultar')
def importar_dados():
    if not pode_importar_dados():
        abort(403)
    template = 'financeiro/importar_dados.html'
    if request.method == 'GET':
        return render_template(template)

    assinatura = URLSafeTimedSerializer(current_app.secret_key, salt='financeiro-importar-lote')
    previa = request.form.get('previa')
    try:
        if previa:
            dados = assinatura.loads(previa, max_age=1800)
            if dados['usuario'] != current_user.id or dados['csrf'] != session['financeiro_csrf']:
                raise BadSignature('Prévia de outra sessão')
            lote = dados['lote']
            # Serializa validação e gravação em relação aos demais escritores.
            dialeto = db.engine.dialect.name
            if dialeto == 'sqlite':
                db.session.execute(text('BEGIN IMMEDIATE'))
            elif dialeto == 'postgresql':
                db.session.execute(text('LOCK TABLE financeiro_clientes, financeiro_contratos, '
                                        'financeiro_parcelas IN SHARE ROW EXCLUSIVE MODE'))
        else:
            arquivo = request.files.get('planilha')
            if not arquivo or not arquivo.filename.lower().endswith('.xlsx'):
                raise ValueError('Selecione um arquivo Excel .xlsx.')
            lote = ler_lote(arquivo.stream)

        resultado = validar_lote(lote)
        liberado = not resultado['erros'] and bool(resultado['contratos'])
        if previa and liberado:
            clientes, contratos, parcelas, recebimentos = gravar_lote(resultado, current_user.id)
            db.session.commit()
            flash(f'Importação concluída. {clientes} cliente(s), {contratos} contrato(s), '
                  f'{parcelas} parcela(s) e {recebimentos} recebimento(s) importados.', 'success')
            return redirect(url_for('financeiro.lancamentos'))
        if previa:
            db.session.rollback()
        elif liberado:
            previa = assinatura.dumps(dict(usuario=current_user.id, csrf=session['financeiro_csrf'], lote=lote))
            if len(previa) > LIMITE_PREVIA_FINANCEIRA:
                raise ValueError('Divida a planilha em lotes menores, mantendo cada contrato com todas as suas parcelas.')
        return render_template(template, resultado=resultado, previa=previa if liberado else None)
    except BadSignature:
        flash('A prévia expirou ou pertence a outra sessão. Selecione a planilha novamente.', 'danger')
        return render_template(template), 400
    except ValueError as erro:
        db.session.rollback()
        flash(str(erro), 'danger')
        return render_template(template), 400
    except SQLAlchemyError:
        db.session.rollback()
        current_app.logger.exception('Falha na importação financeira em lote')
        flash('A importação não foi concluída. Nenhum registro foi gravado. Confira a planilha novamente.', 'danger')
        return render_template(template), 409


@bp.route('/clientes/importar', methods=['GET', 'POST'])
@acesso('cadastros')
def importar_clientes():
    if request.method == 'GET':
        return render_template('financeiro/importar_clientes.html')

    assinatura = URLSafeTimedSerializer(current_app.secret_key, salt='financeiro-importar-clientes')
    token = request.form.get('previa')
    existentes = {chave_cliente(nome) for nome, in db.session.query(ClienteFinanceiro.nome)}

    if token:
        try:
            dados = assinatura.loads(token, max_age=1800)
            if dados['usuario'] != current_user.id:
                raise BadSignature('Usuário diferente')
        except BadSignature:
            flash('A prévia expirou. Selecione a planilha novamente.', 'danger')
            return redirect(url_for('financeiro.importar_clientes'))

        nomes = dados['nomes']
        novos = [nome for nome in nomes if chave_cliente(nome) not in existentes]
        db.session.add_all(
            ClienteFinanceiro(nome=nome, ativo=True, criado_por=current_user.id)
            for nome in novos
        )
        db.session.commit()
        flash(f'Importação concluída. Novos cadastros: {len(novos)}. Já existentes: {len(nomes) - len(novos)}.', 'success')
        return redirect(url_for('financeiro.clientes'))

    planilha = request.files.get('planilha')
    if not planilha or not planilha.filename.lower().endswith('.xlsx'):
        flash('Selecione um arquivo Excel .xlsx.', 'danger')
        return render_template('financeiro/importar_clientes.html'), 400
    try:
        nomes, repetidos, invalidos = ler_clientes(planilha.stream)
    except ValueError as erro:
        flash(str(erro), 'danger')
        return render_template('financeiro/importar_clientes.html'), 400

    novos, cadastrados = [], []
    for linha, nome in nomes:
        grupo = cadastrados if chave_cliente(nome) in existentes else novos
        grupo.append((linha, nome))
    previa = assinatura.dumps({'usuario': current_user.id, 'nomes': [nome for _, nome in novos]})
    return render_template(
        'financeiro/importar_clientes.html', previa=previa, novos=novos,
        cadastrados=cadastrados, repetidos=repetidos, invalidos=invalidos,
    )


@bp.route('/clientes/<int:cliente_id>/importar-lancamentos', methods=['GET', 'POST'])
@acesso('contratos')
def importar_lancamentos_cliente(cliente_id):
    if not permitido('receber'):
        abort(403)
    cliente = db.get_or_404(ClienteFinanceiro, cliente_id)
    prefixo = f'PLANILHA-{cliente.id}-'
    abas = {'vendas': 'venda e manutencao', 'comodatos': 'comodatos'}
    importados = set()
    for contrato in ContratoFinanceiro.query.filter_by(cliente_id=cliente.id):
        if contrato.codigo.startswith((prefixo + 'COMODATOS-', 'START-COM-')):
            importados.add('comodatos')
        elif contrato.codigo.startswith((prefixo + 'VENDAS-', 'START-VM-')):
            importados.add('vendas')
        elif contrato.codigo.startswith(prefixo):
            importados.add('comodatos' if contrato.modalidade.startswith('comodato_') else 'vendas')

    template = 'financeiro/importar_lancamentos_cliente.html'
    if request.method == 'GET':
        return render_template(template, cliente=cliente, importados=importados)

    assinatura = URLSafeTimedSerializer(current_app.secret_key, salt='financeiro-importar-lancamentos-v7')
    if len(importados) == len(abas):
        flash('As duas abas já foram importadas para este cliente.', 'info')
        return render_template(template, cliente=cliente, importados=importados), 409
    token = request.form.get('previa')
    if token:
        try:
            dados = assinatura.loads(token, max_age=1800)
            if (dados['usuario'], dados['cliente'], dados['nome']) != (current_user.id, cliente.id, cliente.nome):
                raise BadSignature('A prévia pertence a outro cadastro.')
        except BadSignature:
            flash('A prévia expirou ou o cadastro mudou. Selecione a planilha novamente.', 'danger')
            return redirect(url_for('financeiro.importar_lancamentos_cliente', cliente_id=cliente.id))
        grupos = dados['grupos']
        if any(g['origem'] in importados for g in grupos):
            flash('Houve outra importação. Confira a planilha novamente.', 'warning')
            return render_template(template, cliente=cliente, importados=importados), 409
        for numero, grupo in enumerate(grupos, 1):
            if grupo['dados']['modalidade'].startswith('comodato_') and grupo['dados']['base'] is None:
                try:
                    grupo['dados']['base'] = str(dinheiro(request.form.get(f'base_{numero}')))
                except ValueError:
                    flash(f'Informe a base mensal confirmada para o contrato {numero}.', 'danger')
                    return render_template(template, cliente=cliente, importados=importados, grupos=grupos,
                                           pendencias=(), previa=token), 400
            fornecedor = request.form.get(f'fornecedor_{numero}', grupo['dados']['fornecedor']).strip()
            if len(fornecedor) > 160:
                flash(f'Informe um fornecedor com até 160 caracteres no contrato {numero}.', 'danger')
                return render_template(template, cliente=cliente, importados=importados, grupos=grupos,
                                       pendencias=(), previa=token), 400
            forma = request.form.get(f'forma_pagamento_{numero}', grupo['dados']['forma_pagamento']).strip()
            if len(forma) > 80:
                flash(f'Informe uma forma de pagamento com até 80 caracteres no contrato {numero}.', 'danger')
                return render_template(template, cliente=cliente, importados=importados, grupos=grupos,
                                       pendencias=(), previa=token), 400
            grupo['dados']['fornecedor'] = fornecedor
            grupo['dados']['forma_pagamento'] = forma
        for numero, grupo in enumerate(grupos, 1):
            for linha in grupo['parcelas']:
                if not linha.get('conferir_recebido'):
                    continue
                campo = f"recebido_{numero}_{linha['linha']}"
                try:
                    linha['recebido'] = str(dinheiro(request.form.get(campo)))
                except ValueError:
                    flash(f"Informe o valor recebido na linha {linha['linha']} antes de importar.", 'danger')
                    return render_template(template, cliente=cliente, importados=importados, grupos=grupos,
                                           pendencias=(), previa=token), 400
        try:
            contadores = dict.fromkeys(abas, 0)
            for grupo in grupos:
                origem = grupo['origem']
                contadores[origem] += 1
                importar_grupo_cliente(cliente, f'{prefixo}{origem.upper()}-{contadores[origem]}', grupo)
            db.session.commit()
        except ValueError as erro:
            db.session.rollback()
            flash(str(erro), 'danger')
            return render_template(template, cliente=cliente, importados=importados, grupos=grupos,
                                   pendencias=(), previa=token), 400
        except IntegrityError:
            db.session.rollback()
            flash('Os dados mudaram durante a importação. Confira os contratos do cliente.', 'danger')
        else:
            flash('Lançamentos importados para este cliente.', 'success')
        return redirect(url_for('financeiro.cliente', cliente_id=cliente.id))

    planilha = request.files.get('planilha')
    try:
        if not planilha or not planilha.filename.lower().endswith('.xlsx'):
            raise ValueError('Selecione um arquivo Excel .xlsx.')
        grupos, pendencias = ler_lancamentos_cliente(
            planilha.stream, cliente.nome, ignorar_abas={abas[t] for t in importados})
        if importados:
            flash('A aba já importada foi ignorada. A conferência considera apenas a outra aba.', 'info')
    except ValueError as erro:
        flash(str(erro), 'danger')
        return render_template(template, cliente=cliente, importados=importados), 400

    token = None
    if grupos and not pendencias:
        token = assinatura.dumps(dict(usuario=current_user.id, cliente=cliente.id, nome=cliente.nome, grupos=grupos))
    return render_template(template, cliente=cliente, importados=importados, grupos=grupos, pendencias=pendencias, previa=token)


def importar_grupo_cliente(cliente, codigo, grupo):
    dados = grupo['dados']
    linhas = grupo['parcelas']
    total = None
    if dados['modalidade'] != 'comodato_variavel':
        soma = sum(Decimal(linha['valor_real'] if linha['valor_real'] is not None else linha['previsao'])
                   for linha in linhas)
        total = dinheiro(str(soma))
    contrato = ContratoFinanceiro(
        codigo=codigo, cadastro_cliente=cliente, cliente=cliente.nome,
        modalidade=dados['modalidade'], fornecedor=dados['fornecedor'] or None,
        forma_pagamento=dados['forma_pagamento'] or None, quantidade_parcelas=len(linhas),
        primeiro_vencimento=data_valida(linhas[0]['vencimento']),
        base_mensal=Decimal(dados['base'] or linhas[0]['previsao']),
        valor_total=total,
        criado_por=current_user.id,
        observacao=f"Importado da aba {grupo['aba']}, linhas {linhas[0]['linha']}–{linhas[-1]['linha']}.",
    )
    db.session.add(contrato)
    for numero, linha in enumerate(linhas, 1):
        parcela = ParcelaFinanceira(
            numero=numero, vencimento=data_valida(linha['vencimento']), previsao=Decimal(linha['previsao']),
            valor_real=Decimal(linha['valor_real']) if linha['valor_real'] is not None else None,
            nota_kit=linha['nota'] or None, observacao=linha['observacao'] or None,
        )
        contrato.parcelas.append(parcela)
        if linha['data_pagamento']:
            parcela.recebimentos.append(RecebimentoFinanceiro(
                valor=Decimal(linha['recebido']), data_pagamento=data_valida(linha['data_pagamento']),
                criado_por=current_user.id,
            ))


def salvar_cliente(item):
    nome = request.form.get('nome','').strip()
    documento = ''.join(c for c in request.form.get('documento','') if c.isdigit()) or None
    email = request.form.get('email','').strip()
    if not nome or len(nome)>160:
        raise ValueError('Informe o nome do cliente, com até 160 caracteres.')
    if documento and len(documento) not in (11,14):
        raise ValueError('Informe CPF com 11 dígitos ou CNPJ com 14 dígitos, ou deixe em branco.')
    if email and ('@' not in email or len(email)>160):
        raise ValueError('Informe um e-mail válido.')
    duplicado = ClienteFinanceiro.query.filter(func.lower(ClienteFinanceiro.nome)==nome.lower())
    if item.id:
        duplicado = duplicado.filter(ClienteFinanceiro.id != item.id)
    if not documento and duplicado.first():
        raise ValueError('Já existe um cliente com esse nome. Confira o cadastro ou informe o documento para diferenciá-lo.')
    item.nome=nome
    item.documento=documento
    item.email=email
    item.telefone=request.form.get('telefone','').strip()[:40]
    item.endereco=request.form.get('endereco','').strip()[:240]
    item.observacao=request.form.get('observacao','').strip()
    item.ativo=request.form.get('ativo')=='1'
    item.atualizado_por=current_user.id
    db.session.add(item)
    db.session.commit()


@bp.route('/clientes/novo',methods=['GET','POST'])
@acesso('cadastros')
def novo_cliente():
    item=ClienteFinanceiro(ativo=True,criado_por=current_user.id)
    if request.method=='POST':
        try:
            salvar_cliente(item)
            flash('Cliente cadastrado.', 'success')
            if request.form.get('proximo') == 'contrato' and permitido('contratos') and item.ativo:
                return redirect(url_for('financeiro.novo',cliente_id=item.id))
            if request.form.get('proximo') == 'importar' and permitido('contratos') and permitido('receber'):
                return redirect(url_for('financeiro.importar_lancamentos_cliente', cliente_id=item.id))
            return redirect(url_for('financeiro.clientes'))
        except (ValueError,IntegrityError) as erro:
            db.session.rollback()
            flash(str(erro) if isinstance(erro,ValueError) else 'CPF/CNPJ já cadastrado.','danger')
    return render_template('financeiro/cliente_form.html',cliente=item)


@bp.route('/clientes/<int:cliente_id>/editar',methods=['GET','POST'])
@acesso('cadastros')
def editar_cliente(cliente_id):
    item=db.get_or_404(ClienteFinanceiro,cliente_id)
    if request.method=='POST':
        try:
            salvar_cliente(item)
            flash('Cadastro do cliente atualizado.','success')
            return redirect(url_for('financeiro.clientes'))
        except (ValueError,IntegrityError) as erro:
            db.session.rollback()
            flash(str(erro) if isinstance(erro,ValueError) else 'CPF/CNPJ já cadastrado.','danger')
    return render_template('financeiro/cliente_form.html',cliente=item)


@bp.post('/clientes/<int:cliente_id>/excluir')
@acesso('cadastros')
def excluir_cliente(cliente_id):
    item = db.get_or_404(ClienteFinanceiro, cliente_id)
    vinculado = ContratoFinanceiro.query.filter(or_(
        ContratoFinanceiro.cliente_id == item.id,
        (ContratoFinanceiro.cliente_id.is_(None) & (func.lower(ContratoFinanceiro.cliente) == item.nome.lower())),
    )).first()
    if vinculado:
        flash('Este cliente tem um contrato vinculado. Use Editar para inativar o cadastro.', 'warning')
    else:
        try:
            db.session.delete(item)
            db.session.commit()
            flash('Cliente excluído.', 'success')
        except IntegrityError:
            db.session.rollback()
            flash('O cliente está vinculado a outro registro e foi preservado.', 'warning')
    return redirect(url_for('financeiro.clientes'))


@bp.get('/clientes/<int:cliente_id>')
@acesso('consultar')
def cliente(cliente_id):
    item=db.get_or_404(ClienteFinanceiro,cliente_id)
    parcelas=[p for c in item.contratos for p in c.parcelas]
    totais = resumo(parcelas)
    tem_variavel = any(c.modalidade == 'comodato_variavel' for c in item.contratos)
    if not tem_variavel:
        totais['apurado'] = sum(resumo_contrato(c)['total'] for c in item.contratos)
    return render_template('financeiro/cliente.html', cliente=item, totais=totais, tem_variavel=tem_variavel)


@bp.get('/lancamentos')
@acesso('consultar')
def lancamentos():
    contrato_ajustado = request.args.get('contrato_id', type=int)
    if contrato_ajustado is not None:
        g.confirmacao_ajuste = session.pop(f'ajuste_contrato_{contrato_ajustado}', None)
    cliente_id = request.args.get('cliente_id', type=int)
    cadastro = db.session.get(ClienteFinanceiro, cliente_id) if cliente_id is not None else None
    busca_informada = any(request.args.get(campo, '').strip() for campo in (
        'modalidade',
        'busca', 'cliente_id', 'cliente_legado', 'contrato_id', 'contrato', 'situacao', 'inicio', 'fim',
    ))
    modelos_cliente = modelos_do_cliente(cadastro)
    tem_filtro_cliente = any(request.args.get(campo, '').strip() for campo in (
        'busca', 'cliente_id', 'cliente_legado', 'contrato_id', 'contrato',
    ))
    try:
        parcelas = filtros(incluir_pendentes_por_vencimento=True) if busca_informada else []
        if tem_filtro_cliente:
            args_modelos = request.args.to_dict()
            for campo in ('modalidade', 'situacao', 'inicio', 'fim'):
                args_modelos.pop(campo, None)
            parcelas_modelos = filtros(args_modelos)
            modalidades_existentes = {
                MODELOS_LEGADOS.get(parcela.contrato.modalidade, parcela.contrato.modalidade)
                for parcela in parcelas_modelos
            }
            modelos_cliente = {
                codigo: nome for codigo, nome in modelos_cliente.items()
                if codigo in modalidades_existentes
            }
    except ValueError as erro:
        flash(str(erro),'danger');parcelas=[]
        if tem_filtro_cliente:
            modelos_cliente = {}
    por_contrato = {}
    for parcela in parcelas:
        por_contrato.setdefault(parcela.contrato_id, []).append(parcela)
    contratos_por_cliente = {}
    if not (request.args.get('contrato_id') or request.args.get('contrato')):
        for grupo in por_contrato.values():
            contrato = grupo[0].contrato
            chave = ('cliente_id', contrato.cliente_id) if contrato.cliente_id else ('cliente_legado', contrato.cliente)
            contratos_por_cliente.setdefault(chave, []).append(contrato)
    contratos_para_selecao = {}
    quitados = set()
    for chave, contratos in contratos_por_cliente.items():
        if not tem_filtro_cliente and len(contratos) == 1:
            continue
        for c in contratos:
            if c.parcelas and all(p.recebimentos for p in c.parcelas):
                quitados.add(c.id)
        contratos_para_selecao[chave] = sorted(contratos, key=lambda c: (c.id in quitados, -c.id))
    contratos_agrupados = {c.id for contratos in contratos_para_selecao.values() for c in contratos}
    contratos_detalhados = [(id_contrato, grupo) for id_contrato, grupo in sorted(por_contrato.items())
                            if id_contrato not in contratos_agrupados]
    hoje = hoje_local()
    previas = {
        id_contrato: sorted(
            sorted(grupo, key=lambda p: (bool(p.recebimentos), abs((p.vencimento - hoje).days)))[:4],
            key=lambda p: p.vencimento,
        )
        for id_contrato, grupo in por_contrato.items()
    }
    acordos, legados = {}, set()
    if por_contrato:
        contagens = db.session.query(ParcelaFinanceira.contrato_id, EventoFinanceiro.acao,
            func.count(EventoFinanceiro.id)).join(EventoFinanceiro, EventoFinanceiro.parcela_id == ParcelaFinanceira.id).filter(
            ParcelaFinanceira.contrato_id.in_(list(por_contrato)),
            EventoFinanceiro.acao.in_(('acordo_contrato', 'renegociacao'))
        ).group_by(ParcelaFinanceira.contrato_id, EventoFinanceiro.acao)
        for cid, acao, quantidade in contagens:
            if acao == 'acordo_contrato':
                acordos[cid] = quantidade
            else:
                legados.add(cid)
    eventos = EventoFinanceiro.query.filter(
        EventoFinanceiro.acao == 'mes_sem_cobranca',
        EventoFinanceiro.parcela_id.in_([p.id for p in parcelas]),
    ).order_by(EventoFinanceiro.id.desc()).all() if parcelas else []
    return render_template('financeiro/lancamentos.html', valor_contrato_relatorio=valor_contrato_relatorio,
                           parcelas=parcelas,
        acordos=acordos, legados=legados,
        modelos_cliente=modelos_cliente, cadastro_filtrado=cadastro,
        projecao_contrato=projetar_contrato(parcelas[0].contrato) if parcelas and (
            request.args.get('contrato_id') or request.args.get('contrato')) else None,
        contratos_para_selecao=contratos_para_selecao, quitados=quitados, contratos_detalhados=contratos_detalhados,
        previas=previas, busca_informada=busca_informada,
        meses_sem_cobranca=agrupar_meses_sem_cobranca(eventos))


def tarifa_medicao(contrato):
    return contrato.tarifa_kwh if contrato.tarifa_kwh is not None else Decimal('1.00')


@bp.get('/parcelas/<int:parcela_id>/lancamento')
@acesso('consultar')
def lancamento(parcela_id):
    item=db.get_or_404(ParcelaFinanceira,parcela_id)
    if (request.args.get('medir') == '1' and permitido('apurar') and not item.recebimentos
            and item.contrato.modalidade == 'comodato_variavel'):
        return render_template('financeiro/medicao.html', p=item, tarifa=tarifa_medicao(item.contrato))
    eventos = EventoFinanceiro.query.filter_by(parcela_id=item.id).filter(
        EventoFinanceiro.acao != 'acordo_contrato').order_by(EventoFinanceiro.id.desc()).all()
    revogaveis = saldos_revogaveis(item) if item.recebimentos and permitido('receber') else []
    saldos = [dict(chave=f'{p.id}:{p.versao}', numero=p.numero, centavos=int(p.valor_real * 100))
              for p in revogaveis]
    return render_template('financeiro/lancamento.html', eventos=eventos, seguintes=parcelas_seguintes(item),
                           saldos_revogaveis=saldos, **navegacao_parcela(item.contrato, item))


@bp.post('/parcelas/<int:parcela_id>/observacao')
@acesso('apurar')
def editar_observacao_parcela(parcela_id):
    parcela = db.get_or_404(ParcelaFinanceira, parcela_id)
    try:
        validar_versao(parcela)
        observacao = request.form['observacao_parcela'].strip() or None
        anterior = parcela.observacao
        if observacao != anterior:
            parcela.observacao = observacao
            parcela.versao += 1
            registrar_evento(parcela, 'observacao',
                             f'Observação anterior: {anterior or "—"}. Nova observação: {observacao or "—"}.')
            db.session.commit()
            flash('Observação da parcela atualizada.', 'success')
    except (ValueError, StaleDataError) as erro:
        db.session.rollback()
        flash(str(erro) if isinstance(erro, ValueError) else 'A parcela mudou. Atualize a página.', 'danger')
    return redirect(url_for('financeiro.lancamento', parcela_id=parcela_id, acao='observacao',
                            _anchor='observacao-parcela'))


@bp.post('/parcelas/<int:parcela_id>/dados')
@acesso('apurar')
def dados_parcela(parcela_id):
    parcela=db.get_or_404(ParcelaFinanceira,parcela_id)
    try:
        validar_versao(parcela)
        if parcela.recebimentos:
            raise ValueError('Parcela paga não pode ser alterada.')
        vencimento=data_valida(request.form.get('vencimento'))
        nota=request.form.get('nota_kit', parcela.nota_kit or '').strip()
        observacao=request.form.get('observacao','').strip()
        motivo=request.form.get('motivo','').strip()
        if nota != (parcela.nota_kit or ''):
            validar_nota_fiscal(nota)
        if not motivo:
            raise ValueError('Informe o motivo para registrar a alteração dos dados da parcela.')
        anterior=f'Vencimento: {parcela.vencimento}; nota: {parcela.nota_kit or ""}; observação: {parcela.observacao or ""}.'
        parcela.vencimento=vencimento
        parcela.nota_kit=nota or None
        parcela.observacao=observacao
        parcela.versao+=1
        db.session.add(EventoFinanceiro(parcela_id=parcela.id,usuario_id=current_user.id,acao='dados_parcela',
            detalhe=f'{anterior} Novo vencimento: {vencimento}; nota: {nota}; observação: {observacao}. Motivo: {motivo}'))
        db.session.commit()
        flash('Dados da parcela atualizados. A previsão e o valor real foram preservados.','success')
    except (ValueError,StaleDataError) as erro:
        db.session.rollback()
        flash(str(erro) if isinstance(erro,ValueError) else 'A parcela foi alterada. Atualize a página.','danger')
    return redirect(url_for('financeiro.lancamento',parcela_id=parcela_id))


@bp.get('/cadastros')
@acesso('consultar')
def cadastros():
    return render_template('financeiro/cadastros.html',tipos=CADASTROS)


@bp.route('/cadastros/modelos-negocio', methods=['GET', 'POST'])
@acesso('cadastros')
def editar_modelos_negocio():
    nomes = nomes_modelos()
    if request.method == 'POST':
        acao = request.form.get('acao')
        if acao == 'excluir':
            codigo = request.form.get('codigo', '')
            if not codigo.startswith('tipo_'):
                abort(400)
            tipo = NomeModeloFinanceiro.query.filter_by(codigo=codigo).with_for_update().first_or_404()
            if ContratoFinanceiro.query.filter_by(modalidade=codigo).first():
                db.session.rollback()
                flash('Este modelo possui contratos e não pode ser excluído.', 'warning')
            else:
                db.session.delete(tipo)
                db.session.commit()
                flash('Modelo de negócio excluído.', 'success')
        elif acao == 'cadastrar':
            nome = ' '.join(request.form.get('nome', '').split())
            if not nome or len(nome) > 80:
                flash('Informe um nome com até 80 caracteres.', 'danger')
            elif any(normalizar_busca(atual) == normalizar_busca(nome) for atual in nomes.values()):
                flash('Esse nome já está em uso.', 'danger')
            else:
                try:
                    db.session.add(NomeModeloFinanceiro(codigo='tipo_' + uuid4().hex, nome=nome))
                    db.session.commit()
                except IntegrityError:
                    db.session.rollback()
                    flash('Esse nome já está em uso.', 'danger')
                else:
                    flash('Modelo de negócio cadastrado.', 'success')
        else:
            abort(400)
        g.pop('nomes_modelos_financeiros', None)
        return redirect(url_for('financeiro.editar_modelos_negocio'))

    usados = {codigo for codigo, in db.session.query(ContratoFinanceiro.modalidade).distinct()}
    return render_template('financeiro/modelos_negocio.html', nomes=nomes,
                           padroes=MODELOS_NEGOCIO, usados=usados)


@bp.route('/cadastros/<tipo>',methods=['GET','POST'])
@acesso('cadastros')
def cadastro_auxiliar(tipo):
    if tipo not in CADASTROS:
        abort(404)
    if request.method=='POST':
        try:
            nome=request.form.get('nome','').strip()
            limite = 160 if tipo == 'fornecedores' else 80
            if not nome or len(nome) > limite:
                raise ValueError(f'Informe um nome com até {limite} caracteres.')
            existente=CadastroFinanceiro.query.filter_by(tipo=tipo).filter(func.lower(CadastroFinanceiro.nome)==nome.lower()).first()
            if existente and existente.ativo:
                raise ValueError('Esse cadastro já existe. Utilize a opção de editar.')
            if existente:
                existente.ativo = True
                existente.atualizado_por = current_user.id
            else:
                db.session.add(CadastroFinanceiro(tipo=tipo,nome=nome,ativo=True,criado_por=current_user.id))
            db.session.commit()
            flash('Cadastro incluído e disponível para novas negociações.','success')
            return redirect(url_for('financeiro.cadastro_auxiliar',tipo=tipo))
        except (ValueError,IntegrityError) as erro:
            db.session.rollback()
            flash(str(erro) if isinstance(erro,ValueError) else 'Esse cadastro já existe.','danger')
    todos = CadastroFinanceiro.query.filter_by(tipo=tipo).all()
    cadastrados = {item.nome.casefold(): item for item in todos}
    itens = [(item.nome, item.id) for item in todos if item.ativo]
    itens.extend((nome, None) for nome in opcoes_auxiliares(tipo) if nome.casefold() not in cadastrados)
    return render_template('financeiro/cadastro_auxiliar.html',tipo=tipo,titulo=CADASTROS[tipo],
        itens=sorted(itens, key=lambda item: item[0].casefold()))


def opcoes_auxiliares(tipo):
    padrao = FORNECEDORES if tipo == 'fornecedores' else FORMAS_PAGAMENTO
    coluna = ContratoFinanceiro.fornecedor if tipo == 'fornecedores' else ContratoFinanceiro.forma_pagamento
    return opcoes_cadastro(tipo, padrao, [nome for nome, in db.session.query(coluna).distinct()])


def contratos_do_cadastro(tipo, nome):
    coluna = ContratoFinanceiro.fornecedor if tipo == 'fornecedores' else ContratoFinanceiro.forma_pagamento
    return ContratoFinanceiro.query.filter(func.lower(func.trim(coluna)) == nome.lower())


def obter_cadastro_auxiliar(tipo, item_id):
    if tipo not in CADASTROS:
        abort(404)
    if item_id is not None:
        item = db.get_or_404(CadastroFinanceiro, item_id)
        if item.tipo != tipo:
            abort(404)
        return item
    nome = request.args.get('nome', '')
    if nome not in opcoes_auxiliares(tipo) or CadastroFinanceiro.query.filter_by(tipo=tipo).filter(
        func.lower(CadastroFinanceiro.nome) == nome.lower()
    ).first():
        abort(404)
    return CadastroFinanceiro(tipo=tipo, nome=nome, ativo=True, criado_por=current_user.id)


@bp.route('/cadastros/<tipo>/opcao/editar', defaults={'item_id': None}, methods=['GET', 'POST'])
@bp.route('/cadastros/<tipo>/<int:item_id>/editar', methods=['GET', 'POST'])
@acesso('cadastros')
def editar_cadastro_auxiliar(tipo,item_id):
    item = obter_cadastro_auxiliar(tipo, item_id)
    if request.method == 'GET':
        return render_template('financeiro/cadastro_auxiliar_editar.html', tipo=tipo, item=item)
    try:
        if 'nome' in request.form:
            nome = request.form['nome'].strip()
            limite = 160 if tipo == 'fornecedores' else 80
            if not nome or len(nome) > limite:
                raise ValueError(f'Informe um nome com até {limite} caracteres.')
            duplicado = CadastroFinanceiro.query.filter_by(tipo=tipo).filter(
                func.lower(CadastroFinanceiro.nome) == nome.lower(), CadastroFinanceiro.id != item.id).first()
            if duplicado or (item.nome.casefold() != nome.casefold() and
                             any(opcao.casefold() == nome.casefold() for opcao in opcoes_auxiliares(tipo))):
                raise ValueError('Esse nome já está cadastrado.')
            anteriores = FORNECEDORES if tipo == 'fornecedores' else FORMAS_PAGAMENTO
            if item.nome.casefold() != nome.casefold() and (
                any(item.nome.casefold() == padrao.casefold() for padrao in anteriores)
                or contratos_do_cadastro(tipo, item.nome).first()
            ):
                nome_anterior = item.nome
                item.nome = nome
                if item.id is not None:
                    db.session.flush()
                db.session.add(CadastroFinanceiro(tipo=tipo, nome=nome_anterior, ativo=False, criado_por=current_user.id))
            else:
                item.nome = nome
        item.ativo='nome' in request.form or request.form.get('ativo')=='1'
        item.atualizado_por=current_user.id
        db.session.add(item)
        db.session.commit()
        flash('Cadastro atualizado.', 'success')
    except (ValueError, IntegrityError) as erro:
        db.session.rollback()
        flash(str(erro) if isinstance(erro, ValueError) else 'Não foi possível atualizar o cadastro.', 'danger')
        if 'nome' in request.form:
            return render_template('financeiro/cadastro_auxiliar_editar.html', tipo=tipo, item=item), 400
    return redirect(url_for('financeiro.cadastro_auxiliar',tipo=tipo))


@bp.post('/cadastros/<tipo>/opcao/excluir', defaults={'item_id': None})
@bp.post('/cadastros/<tipo>/<int:item_id>/excluir')
@acesso('cadastros')
def excluir_cadastro_auxiliar(tipo, item_id):
    item = obter_cadastro_auxiliar(tipo, item_id)
    try:
        padroes = FORNECEDORES if tipo == 'fornecedores' else FORMAS_PAGAMENTO
        if item.id is None or any(item.nome.casefold() == p.casefold() for p in padroes) or contratos_do_cadastro(tipo, item.nome).first():
            item.ativo = False
            item.atualizado_por = current_user.id
            db.session.add(item)
        else:
            db.session.delete(item)
        db.session.commit()
        flash('Opção removida dos novos lançamentos.', 'success')
    except IntegrityError:
        db.session.rollback()
        flash('Não foi possível excluir o cadastro.', 'danger')
    return redirect(url_for('financeiro.cadastro_auxiliar', tipo=tipo))


@bp.get('/registros/novo')
@acesso('contratos')
def novo_registro():
    return novo()


@bp.get('/consultas')
@acesso('consultar')
def consultas():
    try:
        parcelas=filtros()
    except ValueError as erro:
        flash(str(erro),'danger');parcelas=[]
    return render_template('financeiro/consultas.html',parcelas=parcelas,totais=resumo(parcelas),
        responsaveis=Usuario.query.filter(Usuario.id.in_(db.session.query(ContratoFinanceiro.criado_por))).order_by(Usuario.nome).all())


@bp.get('/exportacoes')
@acesso('exportar')
def exportacoes():
    return redirect(url_for('financeiro.relatorios'))


def arquivo_exportacao(cabecalho,linhas,nome, *, titulo_aba=None, aba_adicional=None, percentuais=(), analise=None):
    formato=request.args.get('formato','csv')
    if formato not in ('csv','xlsx'):
        abort(400,'Formato de exportação inválido.')
    def seguro(valor):
        if valor is None:
            return ''
        if isinstance(valor,Decimal):
            return float(valor) if formato=='xlsx' else format(valor,'.2f').replace('.',',')
        if isinstance(valor,(int,float)):
            return valor
        texto=str(valor)
        return "'"+texto if texto.lstrip().startswith(('=','+','-','@')) else texto
    if formato=='xlsx':
        from openpyxl import Workbook
        from openpyxl.comments import Comment
        from openpyxl.styles import Font, PatternFill
        workbook=Workbook()
        def preencher_aba(sheet, titulo, colunas, registros):
            sheet.title = titulo[:31]
            sheet.append(colunas)
            for registro in registros:
                sheet.append([seguro(valor) for valor in registro])
            for cell in sheet[1]:
                cell.font=Font(bold=True,color='FFFFFF');cell.fill=PatternFill('solid',fgColor='193055')
                if 'Projeção atualizada' in colunas and 'Em atraso' in colunas:
                    notas_variavel = {
                        'Previsão inicial': 'Soma das previsões iniciais das parcelas.',
                        'Projeção atualizada': 'Geração já apurada mais saldo futuro ajustado.',
                        'Recebido': 'Pagamentos acumulados dos contratos selecionados.',
                        'A receber (projetado)': 'Parcelas medidas em aberto mais a previsão futura ajustada.',
                        'Em atraso': 'Parte vencida já incluída em A receber.',
                    }
                    if cell.value in notas_variavel:
                        cell.comment = Comment(notas_variavel[cell.value], 'LogiStock')
                if 'Valor total em atraso' in colunas:
                    notas = {
                        'Valor total de contratos': 'Cada contrato com total definido é contado uma única vez. No comodato variável, soma os valores apurados e a estimativa das parcelas sem medição.',
                        'Valor total recebido': 'Pagamentos registrados com data de pagamento no período.',
                        'Valor total a receber': 'Parcelas não pagas com vencimento no período, inclusive as vencidas.',
                        'Valor total em atraso': 'Parte do total a receber que já venceu e continua sem pagamento.',
                    }
                    if cell.value in notas:
                        cell.comment = Comment(notas[cell.value], 'LogiStock')
            if sheet.cell(sheet.max_row, 1).value == 'Total geral' and ('Valor total de contratos' in colunas or 'Projeção atualizada' in colunas):
                for cell in sheet[sheet.max_row]:
                    cell.font = Font(bold=True, color='193055')
                    cell.fill = PatternFill('solid', fgColor='E7F0FC')
            sheet.freeze_panes='A2';sheet.auto_filter.ref=sheet.dimensions
            sheet.print_title_rows = '1:1'
            sheet.page_setup.orientation = 'landscape'
            sheet.sheet_properties.pageSetUpPr.fitToPage = True
            sheet.page_setup.fitToWidth = 1
            sheet.page_setup.fitToHeight = 0
            sheet.row_dimensions[1].height = 22
            for column in sheet.columns:
                sheet.column_dimensions[column[0].column_letter].width=min(48,max(16,max(len(str(c.value or '')) for c in column)+5))
            for row in sheet.iter_rows(min_row=2):
                for cell in row:
                    if isinstance(cell.value,float):
                        cell.number_format = '0.00%' if colunas[cell.column - 1] in percentuais else '#,##0.00'

        preencher_aba(workbook.active, titulo_aba or nome, cabecalho, linhas)
        if aba_adicional:
            sheet = workbook.create_sheet()
            preencher_aba(sheet, *aba_adicional)
        if analise:
            resumo, parcelas, percentuais = analise
            sheet = workbook.create_sheet()
            preencher_aba(sheet, 'Análise percentual', *resumo)
            sheet.append([])
            sheet.append(['Contrato completo · Todas as parcelas'])
            sheet.cell(sheet.max_row, 1).font = Font(bold=True, color='193055')
            cabecalho_mensal, registros = parcelas
            sheet.append(cabecalho_mensal)
            inicio = sheet.max_row
            for cell in sheet[inicio]:
                cell.font = Font(bold=True, color='FFFFFF')
                cell.fill = PatternFill('solid', fgColor='193055')
            for registro in registros:
                sheet.append([seguro(valor) for valor in registro])
            for row in sheet.iter_rows(min_row=inicio + 1, max_col=len(cabecalho_mensal)):
                for cell in row:
                    if isinstance(cell.value, float):
                        cell.number_format = '0.00%' if cabecalho_mensal[cell.column - 1] in percentuais else '#,##0.00'
            for cell in sheet[inicio][:len(cabecalho_mensal)]:
                dim = sheet.column_dimensions[cell.column_letter]
                dim.width = max(dim.width, len(cell.value) + 5)
            sheet.column_dimensions['I'].width = max(sheet.column_dimensions['I'].width, 24)
            from openpyxl.utils import get_column_letter
            sheet.auto_filter.ref = f'A{inicio}:{get_column_letter(len(cabecalho_mensal))}{sheet.max_row}'
            sheet.cell(inicio, 9).comment = Comment('Ajuste acumulado até esta medição, calculado sobre a maior das somas prevista e apurada.', 'LogiStock')
            sheet.cell(inicio, 10).comment = Comment('Previsão das parcelas ainda sem medição naquele ponto do contrato. Não inclui parcelas vencidas já medidas.', 'LogiStock')
            sheet.freeze_panes = 'C2'
            sheet.print_title_rows = f'{inicio}:{inicio}'
        output=io.BytesIO();workbook.save(output);output.seek(0)
        return send_file(output,as_attachment=True,download_name=nome+'.xlsx',
            mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    output=io.StringIO();writer=csv.writer(output,delimiter=';');writer.writerow(cabecalho)
    writer.writerows([seguro(valor) for valor in linha] for linha in linhas)
    return Response('\ufeff'+output.getvalue(),mimetype='text/csv; charset=utf-8',
        headers={'Content-Disposition':f'attachment; filename={nome}.csv'})


@bp.get('/exportacoes/cadastros')
@acesso('exportar')
def exportar_cadastros():
    conjunto=request.args.get('conjunto','clientes')
    cliente_id=request.args.get('cliente_id','').strip()
    if cliente_id and not cliente_id.isdigit():
        abort(400,'Cliente inválido.')
    if conjunto=='clientes':
        query=ClienteFinanceiro.query
        if cliente_id:
            query=query.filter_by(id=int(cliente_id))
        return arquivo_exportacao(['Cliente','CPF/CNPJ','Telefone','E-mail','Endereço','Situação','Observação'],
            [[c.nome,c.documento,c.telefone,c.email,c.endereco,'Ativo' if c.ativo else 'Inativo',c.observacao]
             for c in query.order_by(ClienteFinanceiro.nome).all()],'clientes_financeiro')
    if conjunto=='contratos':
        query=ContratoFinanceiro.query
        if cliente_id:
            query=query.filter_by(cliente_id=int(cliente_id))
        return arquivo_exportacao(['Contrato','Cliente','Modelo de negócio','Fornecedor','Forma de pagamento',
            'Parcelas','Primeiro vencimento','Base mensal / parcela','Total contratado','Responsável','Criado em','Observação'],
            [[c.codigo,c.nome_cliente,nomes_modalidades()[c.modalidade],c.fornecedor,c.forma_pagamento,c.quantidade_parcelas,
              c.primeiro_vencimento.isoformat(),c.base_mensal,c.valor_total,
              c.autor.nome,c.criado_em.isoformat(),c.observacao]
             for c in query.order_by(ContratoFinanceiro.id).all()],'contratos_financeiro')
    abort(400,'Conjunto de dados inválido.')


def dados_analise_comodato(desempenhos):
    colunas = ['Cliente', 'Contrato', *(nome for _, nome in INDICADORES_COMODATO)]
    taxas = {'indice', 'reducao', 'desempenho'}
    percentuais = [nome for chave, nome in INDICADORES_COMODATO if chave in taxas]
    percentuais.extend(['Percentual contratual', 'Variação mensal', 'Variação acumulada (%)'])
    resumo, meses = [], []
    for contrato, dados in desempenhos:
        codigo = contrato.codigo
        linha = [contrato.nome_cliente, codigo]
        for chave, _ in INDICADORES_COMODATO:
            valor = dados[chave]
            linha.append(valor / 100 if chave in taxas and valor is not None else valor)
        resumo.append(linha)
        parcelas = sorted(dados.get('parcelas', contrato.parcelas), key=lambda item: item.numero)
        saldo_original = sum((p.previsao for p in parcelas), Decimal('0'))
        previsto = apurado = Decimal('0')
        for p in parcelas:
            medicao = valor_medicao(p)
            variacao = variacao_medicao(p.previsao, medicao)
            acumulada = saldo_projetado = None
            if medicao is not None:
                previsto += p.previsao
                apurado += medicao
                saldo_original -= p.previsao
                acumulada = variacao_medicao(previsto, apurado)
                saldo_projetado = ajustar_previsao(saldo_original, previsto, apurado)
            meses.append([codigo, p.numero, p.vencimento.strftime('%d/%m/%Y'),
                          percentual_comodato_variavel(p.numero) if contrato.previsao_geracao is not None else None,
                          p.previsao, p.geracao_kwh, p.valor_real, variacao, acumulada, saldo_projetado,
                          sum((r.valor for r in p.recebimentos), Decimal('0')) if p.recebimentos else None,
                          situacao(p, dados.get('corte')), dados['por_numero'].get(p.numero),
                          valor_medicao(p), p.juros, p.desconto])
    detalhe = ['Contrato', 'Parcela', 'Vencimento', 'Percentual contratual', 'Previsto',
               'Geração (kWh)', 'Valor a pagar', 'Variação mensal', 'Variação acumulada (%)', 'Saldo futuro projetado (R$)',
               'Recebido', 'Situação', 'Projeção ajustada', 'Apurado pela geração', 'Juros', 'Desconto']
    return (colunas, resumo), (detalhe, meses), percentuais


@bp.get('/relatorios/exportar')
@acesso('exportar')
def exportar():
    quadro = request.args.get('quadro', '')
    por_modelo = quadro == 'completo'
    args = periodo_relatorio({campo: request.args[campo] for campo in FILTROS_RELATORIO_GERAL if campo in request.args}
                             if por_modelo else request.args)
    operacao = 'venda' if quadro == 'venda_sistema' else quadro or args.get('modalidade', '')
    titulo = nomes_modalidades().get(operacao) or QUADROS_FINANCEIROS.get(quadro)
    nome_operacao = secure_filename(normalizar_busca(titulo)).replace('_', '-')
    sintetico = visao_do_relatorio(args) == 'resumo'
    combinado = request.args.get('formato') == 'xlsx' and request.args.get('abas') == '1'
    try:
        if request.args.get('projecao') == '1':
            return arquivo_exportacao(*linhas_projecao(projecao_vencimentos(args)), 'projecao_vencimentos')
        parcelas, grupos, total_geral, por_modelo = dados_relatorio(
            args, incluir_analise_excel=combinado and quadro == 'comodato_variavel'
        )
    except ValueError as erro:
        abort(400, str(erro))
    if request.args.get('analise') == '1':
        if quadro != 'comodato_variavel' or not total_geral['desempenhos'] or request.args.get('formato') != 'xlsx':
            abort(400, 'Selecione um cliente ou contrato de comodato variável.')
        resumo, mensal, taxas = dados_analise_comodato(total_geral['desempenhos'])
        return arquivo_exportacao(*resumo, 'analise_comodato', titulo_aba='Acumulado',
                                  aba_adicional=('Parcelas', *mensal), percentuais=taxas)
    if request.args.get('variavel') == '1':
        return arquivo_exportacao(COLUNAS_VARIAVEL, total_geral['estimativas'], 'projecao_comodato')
    if sintetico or combinado:
        colunas = TOTAIS_VARIAVEL if quadro == 'comodato_variavel' else TOTAIS_GERAIS
        linhas_resumo = [[nome, *(totais[chave] for chave, _ in colunas)] for nome, totais in grupos]
        if por_modelo or len(grupos) > 1:
            linhas_resumo.append(['Total geral', *(total_geral[chave] for chave, _ in colunas)])
        cabecalho_resumo = ['Modelo de negócio' if por_modelo else 'Cliente', *(rotulo for _, rotulo in colunas)]
        if args.get('competencia'):
            cabecalho_resumo.append('Competência')
            ano, mes = args['competencia'].split('-')
            for linha in linhas_resumo:
                linha.append(f'{mes}/{ano}')
        if not combinado:
            return arquivo_exportacao(cabecalho_resumo, linhas_resumo, nome_operacao or 'financeiro_sintetico',
                                      titulo_aba='financeiro_sintetico')
    cabecalho = ['Contrato', 'Cliente', 'Modelo de negócio', 'Parcela', 'Vencimento', 'Valor total do contrato',
                 'Valor da parcela', 'Situação', 'Data do pagamento', 'Valor recebido', 'Registrado por', 'Demonstração',
                 'Fornecedor', 'Forma de pagamento', 'NF', 'Observação', 'Competência', 'Desconto', 'Juros']
    totais_contratos = {
        contrato.id: (total_geral['por_contrato'][contrato.id] if quadro == 'comodato_variavel' else valor_contrato_relatorio(contrato))
        for contrato in {p.contrato for p in parcelas}
    }
    linhas=[]
    for p in parcelas:
        r = p.recebimentos[0] if p.recebimentos else None
        linhas.append([p.contrato.codigo,p.contrato.nome_cliente,nomes_modalidades()[p.contrato.modalidade],
            p.numero,p.vencimento.strftime('%d/%m/%Y'),totais_contratos[p.contrato_id],p.valor_real,
            'Quitada com desconto' if r and p.desconto else SITUACOES_RELATORIO[situacao(p, total_geral.get('corte'))],
            r.data_pagamento.strftime('%d/%m/%Y') if r else '',r.valor if r else '',r.autor.nome if r else '',
            'Sim' if p.contrato.demonstracao else 'Não',p.contrato.fornecedor,p.contrato.forma_pagamento,p.nota_kit,
            p.observacao or p.contrato.observacao_comercial,p.vencimento.strftime('%m/%Y'),p.desconto,p.juros])
    if combinado:
        return arquivo_exportacao(cabecalho_resumo, linhas_resumo, nome_operacao or 'financeiro', titulo_aba='Sintético',
                                   aba_adicional=('Analítico', cabecalho, linhas),
                                   analise=dados_analise_comodato(total_geral['desempenhos'])
                                   if quadro == 'comodato_variavel' and total_geral['desempenhos'] else None)
    return arquivo_exportacao(cabecalho, linhas, nome_operacao or 'financeiro', titulo_aba='financeiro')
