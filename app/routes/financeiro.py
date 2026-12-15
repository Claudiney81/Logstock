import csv
import io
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
    gerar_parcelas, resumo, resumo_contrato, situacao, vencimento_mensal,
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
            item.codigo: item.nome for item in NomeModeloFinanceiro.query.all() if item.codigo in MODELOS_NEGOCIO
        }}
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
                resumo_contrato=resumo_contrato,
                fator_reajuste_comodato=fator_reajuste_comodato,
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
QUADROS_COM_MEDICAO = ('', 'comodatos', 'comodato_variavel')
FILTROS_RELATORIO_GERAL = ('quadro', 'inicio', 'fim', 'visao')


def modalidades_do_quadro(quadro):
    grupos = QUADROS_ANTIGOS[quadro][1] if quadro in QUADROS_ANTIGOS else (quadro,)
    return [m for grupo in grupos for m in MODALIDADES_POR_QUADRO.get(grupo, ())]


def filtros(args=None, carregar_relacoes=False):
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
        if modalidade not in MODALIDADES:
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
    if status:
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
            if not codigo or len(codigo) > 80 or not cliente or len(cliente) > 160 or modalidade not in MODALIDADES:
                raise ValueError('Informe código, cliente e modelo de negócio válidos.')
            quantidade = int(request.form.get('quantidade_parcelas', '0'))
            if not 1 <= quantidade <= 600:
                raise ValueError('O contrato deve ter entre 1 e 600 parcelas.')
            variavel = modalidade == 'comodato_variavel'
            nova_variavel = variavel and ('previsao_geracao' in request.form or 'tarifa_kwh' in request.form)
            forma = None if nova_variavel else request.form.get('forma_pagamento', '').strip()[:80]
            validar_pagamento_a_vista(forma, quantidade)
            datas = [] if nova_variavel else request.form.getlist('vencimentos')
            vencimentos = [data_valida(data) for data in datas]
            if request.form.get('calendario') and len(vencimentos) != quantidade:
                raise ValueError('Preencha o vencimento de cada parcela.')
            if vencimentos and (len(vencimentos) != quantidade or vencimentos != sorted(vencimentos)):
                raise ValueError('Informe todas as datas em ordem de vencimento.')
            inicial = vencimentos[0] if vencimentos else data_valida(request.form.get('primeiro_vencimento'))
            if inicial.year + quantidade // 12 > 9998:
                raise ValueError('Período do contrato inválido.')
            total = None if nova_variavel else dinheiro(request.form.get('valor_total'), opcional=True)
            previsao_geracao = tarifa_kwh = None
            valores = None
            valores_informados = request.form.getlist('valores_parcelas')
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
                    raise ValueError('Informe uma previsão mensal e uma tarifa de kWh acima de zero.')
                base = previsao_geracao
            elif vencimentos and not variavel:
                if total is None or total < Decimal('.01') * quantidade:
                    raise ValueError('O valor total precisa cobrir pelo menos um centavo por parcela.')
                base = (total / quantidade).quantize(Decimal('.01'))
            elif vencimentos and variavel and total is not None:
                base = total / quantidade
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
        ParcelaFinanceira.contrato_id == item.id).order_by(EventoFinanceiro.id.desc()).all()
    fornecedores, formas = (), ()
    if permitido('contratos'):
        fornecedores = opcoes_cadastro('fornecedores', FORNECEDORES, [item.fornecedor])
        formas = opcoes_cadastro('formas_pagamento', FORMAS_PAGAMENTO, [item.forma_pagamento])
    return render_template('financeiro/contrato.html', contrato=item, eventos=eventos,
                           fornecedores=fornecedores, formas_pagamento=formas,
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
        valor = dinheiro(request.form.get('valor_real'), opcional=data_editada is not None and parcela.valor_real is None)
        motivo = request.form.get('observacao', '').strip()
        nota = request.form.get('nota_kit', parcela.nota_kit or '').strip()
        if nota != (parcela.nota_kit or ''):
            validar_nota_fiscal(nota)
        vencimento = data_valida(data_editada) if data_editada is not None else parcela.vencimento
        if parcela.valor_real == valor and (parcela.nota_kit or '') == nota and parcela.vencimento == vencimento:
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
                raise ValueError('A soma das parcelas precisa ser igual ao valor contratado. Use Reorganizar parcelas em aberto para redistribuir o saldo.')
        anterior_vencimento = parcela.vencimento
        nota_anterior = parcela.nota_kit or ''
        parcela.valor_real = valor
        parcela.vencimento = vencimento
        parcela.nota_kit = nota
        parcela.versao += 1
        if anterior != valor or nota_anterior != nota:
            registrar_evento(parcela, 'apuracao', f'Valor anterior: {anterior}; novo: {valor}. {motivo}')
        if anterior_vencimento != vencimento:
            db.session.add(EventoFinanceiro(parcela_id=parcela.id, usuario_id=current_user.id,
                acao='dados_parcela', detalhe=f'Vencimento alterado de {anterior_vencimento:%d/%m/%Y} para {vencimento:%d/%m/%Y}. {motivo}'))
        db.session.commit()
        flash('Parcela atualizada.', 'success')
        if resumo_contrato(parcela.contrato)['divergente']:
            flash('A soma das parcelas difere do valor contratado. Confira o resumo do contrato.', 'warning')
        if request.form.get('proximo') == 'receber' and valor is not None and permitido('receber'):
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
            raise ValueError('Informe o valor real antes de registrar o recebimento.')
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
    parcela.versao += 1
    db.session.add(RecebimentoFinanceiro(parcela_id=parcela.id, valor=valor,
        data_pagamento=data, criado_por=current_user.id, desconto=desconto))
    registrar_evento(parcela, 'recebimento', f'Recebimento: {valor:.2f}. Data: {data:%d/%m/%Y}.')


def registrar_evento(parcela, acao, detalhe):
    db.session.add(EventoFinanceiro(parcela_id=parcela.id, usuario_id=current_user.id,
        acao=acao, detalhe=detalhe))


def parcelas_seguintes(parcela):
    return [p for p in parcela.contrato.parcelas if p.numero > parcela.numero and not p.recebimentos]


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
    if contrato.modalidade not in ('comodato_fixo', 'comodato_variavel'):
        abort(404)
    afetadas = [p for p in contrato.parcelas if p.numero >= parcela.numero]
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

    return render_template('financeiro/mes_sem_cobranca.html', parcela=parcela, calendario=calendario,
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
        evento.detalhe = f'Parcela revogada {saldo.numero} · {evento.detalhe}'
    origem.contrato.parcelas.remove(saldo)
    origem.contrato.quantidade_parcelas = len(origem.contrato.parcelas)
    db.session.delete(saldo)


@bp.route('/contratos/<int:contrato_id>/ajustar/<tipo>', methods=['GET', 'POST'])
@acesso('apurar')
def ajustar_saldo(contrato_id, tipo):
    parcela_id = request.args.get('parcela_id', type=int)
    if tipo not in ('desconto', 'juros') or parcela_id is None:
        abort(404)
    parcela = db.get_or_404(ParcelaFinanceira, parcela_id)
    if parcela.contrato_id != contrato_id:
        abort(404)
    voltar = url_for('financeiro.lancamento', parcela_id=parcela.id)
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
            db.session.commit()
            flash('Desconto aplicado.' if desconto else 'Juros acrescentados.', 'success')
            return redirect(voltar)
        except (ValueError, IntegrityError, StaleDataError) as erro:
            db.session.rollback()
            flash(str(erro) if isinstance(erro, ValueError) else 'O saldo mudou. Confira o contrato e tente novamente.', 'danger')
            return redirect(url_for('financeiro.ajustar_saldo', contrato_id=contrato_id,
                                    tipo=tipo, parcela_id=parcela_id))
    return render_template('financeiro/ajustar_saldo.html', parcela=parcela, ajustavel=ajustavel,
                           desconto=desconto, voltar=voltar)


@bp.route('/contratos/<int:contrato_id>/quitar', methods=['GET', 'POST'])
@acesso('receber')
def quitar(contrato_id):
    contrato = db.get_or_404(ContratoFinanceiro, contrato_id)
    abertas = [p for p in contrato.parcelas if not p.recebimentos]
    versoes = ','.join(f'{p.id}:{p.versao}' for p in abertas)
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
            abertas.sort(key=lambda p: (p.vencimento, p.numero))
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
                mensagem = 'Pagamento registrado. Use Reorganizar parcelas em aberto para ajustar o saldo restante.'
            flash(mensagem, 'success')
            return redirect(url_for('financeiro.lancamentos', contrato_id=contrato.id))
        except (ValueError, IntegrityError, StaleDataError) as erro:
            db.session.rollback()
            flash(str(erro) if isinstance(erro, ValueError) else 'O saldo mudou. Confira as parcelas novamente.', 'danger')
            return redirect(url_for('financeiro.quitar', contrato_id=contrato_id))
    return render_template('financeiro/quitar.html', contrato=contrato, abertas=abertas,
        versoes=versoes, pendente=pendente, total=total)


@bp.route('/contratos/<int:contrato_id>/renegociar', methods=['GET', 'POST'])
@acesso('apurar')
def renegociar(contrato_id):
    contrato = db.get_or_404(ContratoFinanceiro, contrato_id)
    abertas = [p for p in contrato.parcelas if not p.recebimentos]
    versoes = ','.join(f'{p.id}:{p.versao}' for p in abertas)
    pendente = any(p.valor_real is None for p in abertas)
    total = resumo(abertas)['aberto']
    linhas = [(p.valor_real, p.vencimento.isoformat()) for p in abertas]
    erro_formulario = False
    if request.method == 'POST':
        valores = request.form.getlist('valor')
        datas = request.form.getlist('vencimento')
        try:
            if not abertas or pendente or versoes != request.form.get('versoes'):
                raise ValueError('O saldo mudou ou há parcelas a apurar. Confira os lançamentos antes de renegociar.')
            if len(valores) != len(datas) or not 1 <= len(valores) <= max(len(abertas), 600):
                raise ValueError('Informe valores e vencimentos para pelo menos uma parcela.')
            linhas = list(zip(valores, datas))
            valores = [dinheiro(valor) for valor in valores]
            datas = [data_valida(data) for data in datas]
            if sum(valores) != total or any(valor <= 0 for valor in valores):
                raise ValueError('Use valores positivos cuja soma seja igual ao saldo em aberto.')
            if datas != sorted(datas):
                raise ValueError('Informe os vencimentos em ordem.')
            for p, valor, data in zip(abertas, valores, datas):
                registrar_evento(p, 'renegociacao',
                    f'Valor de {p.valor_real:.2f} para {valor:.2f}. Vencimento de {p.vencimento:%d/%m/%Y} para {data:%d/%m/%Y}.')
                p.valor_real = valor
                p.vencimento = data
                p.versao += 1
            removidas = abertas[len(valores):]
            if removidas:
                destino = abertas[len(valores) - 1]
                for anterior in removidas:
                    registrar_evento(destino, 'renegociacao',
                        f'Parcela {anterior.numero} incorporada ao novo calendário. Valor anterior: {anterior.valor_real:.2f}. '
                        f'Vencimento anterior: {anterior.vencimento:%d/%m/%Y}. '
                        f'NF {anterior.nota_kit or "—"}. Observação: {anterior.observacao or "—"}.')
                    eventos = EventoFinanceiro.query.filter_by(parcela_id=anterior.id).all()
                    for evento in eventos:
                        evento.parcela_id = destino.id
                        evento.detalhe = f'Parcela original {anterior.numero} · {evento.detalhe}'
                    destino.previsao += anterior.previsao
                    destino.desconto_concedido += anterior.desconto_concedido
                    destino.juros += anterior.juros
                    db.session.delete(anterior)
            numero = max(p.numero for p in contrato.parcelas)
            novas = []
            for valor, data in zip(valores[len(abertas):], datas[len(abertas):]):
                numero += 1
                nova = ParcelaFinanceira(numero=numero, vencimento=data, previsao=Decimal('0.00'), valor_real=valor)
                contrato.parcelas.append(nova)
                novas.append(nova)
            contrato.quantidade_parcelas = len(contrato.parcelas) - len(removidas)
            db.session.flush()
            for p in novas:
                registrar_evento(p, 'renegociacao', f'Parcela incluída na renegociação. Valor {p.valor_real:.2f}. Vencimento {p.vencimento:%d/%m/%Y}.')
            db.session.commit()
            flash('Renegociação registrada.', 'success')
            return redirect(url_for('financeiro.lancamentos', contrato_id=contrato_id))
        except ValueError as erro:
            flash(str(erro), 'danger')
            erro_formulario = True
        except (IntegrityError, StaleDataError):
            db.session.rollback()
            flash('O calendário mudou. Confira as parcelas antes de tentar novamente.', 'danger')
            return redirect(url_for('financeiro.renegociar', contrato_id=contrato_id))
    return render_template('financeiro/renegociar.html', contrato=contrato, abertas=abertas,
        versoes=versoes, pendente=pendente, total=total, linhas=linhas), 400 if erro_formulario else 200


def agrupar_clientes_relatorio(parcelas, sintetico):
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
            totais=resumo(lancamentos) if sintetico else None,
        ))
    return sorted(clientes, key=lambda item: (
        normalizar_busca(item['nome']), item['documento'] or '', str(item['selecao'])
    ))


def parcelas_por_modelo(parcelas):
    grupos = {}
    for parcela in parcelas:
        modalidade = parcela.contrato.modalidade
        modelo = MODELOS_LEGADOS.get(modalidade, modalidade)
        grupos.setdefault(modelo, []).append(parcela)
    return grupos


def resumo_modelos_do_cliente(parcelas, selecionado):
    if not selecionado:
        return []
    grupos = parcelas_por_modelo(parcelas)
    if len(grupos) < 2:
        return []
    return [(nome, resumo(grupos[modelo])) for modelo, nome in nomes_modelos().items() if modelo in grupos]


def resumo_geral(parcelas, args):
    recebidas = filtros(dict(args, tipo='recebimentos'), carregar_relacoes=True) if (
        args.get('inicio') or args.get('fim')
    ) else parcelas
    grupos = parcelas_por_modelo(parcelas)
    recebido_por_modelo = {}
    for parcela in recebidas:
        modalidade = parcela.contrato.modalidade
        modelo = MODELOS_LEGADOS.get(modalidade, modalidade)
        valor = sum((r.valor for r in parcela.recebimentos), Decimal('0.00'))
        if parcela.recebimentos:
            recebido_por_modelo[modelo] = recebido_por_modelo.get(modelo, Decimal('0.00')) + valor
    linhas = [
        (nome, dict(resumo(grupos.get(modelo, ())), recebido=recebido_por_modelo.get(modelo, Decimal('0.00'))))
        for modelo, nome in nomes_modelos().items() if modelo in grupos or modelo in recebido_por_modelo
    ]
    return linhas, dict(resumo(parcelas), recebido=sum(recebido_por_modelo.values(), Decimal('0.00')))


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
    campos = ('quadro', 'cliente_id', 'cliente_legado', 'contrato', 'contrato_id', 'modalidade',
              'fornecedor', 'busca', 'responsavel_id', 'inicio', 'fim', 'tipo', 'situacao', 'visao', 'escopo', 'pagina')
    relatorio_geral = request.args.get('quadro') == 'completo'
    args = {campo: request.args[campo] for campo in (FILTROS_RELATORIO_GERAL if relatorio_geral else campos)
            if campo in request.args}
    modelo_fixo = args.get('quadro') in ('venda_sistema', 'venda_avulsa', 'manutencao', 'comodato_fixo', 'comodato_variavel')
    if modelo_fixo:
        args.pop('modalidade', None)
    visao = visao_do_relatorio(args)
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
        lista_clientes = request.args.get('imprimir') != '1' and (
            sintetico or bool(busca_cliente) or not (args.get('inicio') or args.get('fim'))
        )
    totais_gerais = None
    linhas_resumo = []
    try:
        parcelas = filtros(args, carregar_relacoes=True)
        if relatorio_geral and sintetico:
            linhas_resumo, totais_gerais = resumo_geral(parcelas, args)
        escopo = {campo: valor for campo, valor in args.items() if campo in
                  ('contrato', 'contrato_id', 'cliente_id', 'cliente_legado', 'modalidade',
                   'fornecedor', 'busca', 'responsavel_id', 'quadro')}
        parcelas_painel = filtros(escopo, carregar_relacoes=True) if not relatorio_geral and any(
            campo in args for campo in ('inicio', 'fim', 'tipo', 'situacao')
        ) else parcelas
    except ValueError as erro:
        flash(str(erro), 'danger')
        parcelas = []
        parcelas_painel = []
    modo_relatorio = visao in ('resumo', 'detalhado')
    clientes_resumo = []
    if lista_clientes and relatorio_geral and not sintetico and busca_cliente:
        args_lista['busca'] = busca_cliente
        clientes_resumo = clientes_do_relatorio_geral(busca_cliente)
    elif not relatorio_geral and ((lista_clientes and busca_cliente) or sintetico):
        clientes_resumo = agrupar_clientes_relatorio(parcelas, sintetico)
        if sintetico:
            linhas_resumo = [(cliente['nome'], cliente['totais']) for cliente in clientes_resumo]
    por_pagina = 20
    paginas = max(1, (len(clientes_resumo) + por_pagina - 1) // por_pagina)
    pagina = min(pagina, paginas)
    inicio = (pagina - 1) * por_pagina
    titulo_quadro = QUADROS_FINANCEIROS.get(args.get('quadro')) if modo_relatorio or relatorio_geral else None
    mostrar_opcoes = not relatorio_geral and (not args.get('quadro') or modo_relatorio)
    cliente_relatorio = db.session.get(ClienteFinanceiro, int(args['cliente_id'])) if (
        args.get('cliente_id', '').isdigit()
    ) else None
    modelos_cliente = modelos_do_cliente(cliente_relatorio)
    resumo_por_modelo = resumo_modelos_do_cliente(parcelas, cliente_selecionado)
    return render_template('financeiro/relatorios.html', parcelas=parcelas,
        situacoes_relatorio=SITUACOES_RELATORIO,
        mostrar_medicao=args.get('quadro', '') in QUADROS_COM_MEDICAO and 'comodato_variavel' in modelos_cliente,
        modelo_fixo=modelo_fixo,
        mostrar_opcoes=mostrar_opcoes, titulo_quadro=titulo_quadro, relatorio_geral=relatorio_geral,
        sintetico=sintetico, linhas_resumo=linhas_resumo, resumo_por_modelo=resumo_por_modelo,
        tipo_relatorio=args.get('tipo', 'cobrancas'),
        totais=totais_gerais if totais_gerais is not None else resumo(parcelas),
        clientes_resumo=clientes_resumo, proximos_meses={} if relatorio_geral else resumo_quatro_meses(parcelas_painel),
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
    if quadro in QUADROS_FINANCEIROS:
        titulo_quadro, grupos = QUADROS_FINANCEIROS[quadro], (quadro,)
    elif quadro in QUADROS_ANTIGOS:
        titulo_quadro, grupos = QUADROS_ANTIGOS[quadro]
    else:
        abort(404)
    busca = request.args.get('busca', '').strip()
    inicio = request.args.get('inicio', '').strip()
    fim = request.args.get('fim', '').strip()
    periodo = bool(inicio or fim)
    try:
        data_inicial = data_valida(inicio) if inicio else None
        data_final = data_valida(fim) if fim else None
        if data_inicial and data_final and data_inicial > data_final:
            raise ValueError('A data inicial deve ser anterior ou igual à data final.')
        erro_periodo = None
    except ValueError as erro:
        erro_periodo = str(erro)

    hoje = hoje_local()
    primeiro_mes = hoje.replace(day=1)
    limite = vencimento_mensal(primeiro_mes, 3)
    quadros = {}
    for chave in grupos if not erro_periodo else ():
        parcelas = filtros({'busca': busca, 'quadro': chave})
        if periodo:
            vencimentos = [
                p for p in parcelas
                if (not data_inicial or p.vencimento >= data_inicial)
                and (not data_final or p.vencimento <= data_final)
            ]
            recebimentos = [
                r for p in parcelas for r in p.recebimentos
                if (not data_inicial or r.data_pagamento >= data_inicial)
                and (not data_final or r.data_pagamento <= data_final)
            ]
            totais = resumo(vencimentos)
            totais['recebido'] = sum(r.valor for r in recebimentos)
            meses = {}
            for p in vencimentos:
                mes = meses.setdefault(p.vencimento.replace(day=1), dict(a_vencer=0, a_apurar=0, pago=0))
                if not p.recebimentos and p.valor_real is None:
                    mes['a_apurar'] += p.previsao
                elif not p.recebimentos and p.vencimento >= hoje:
                    mes['a_vencer'] += p.valor_real
            for r in recebimentos:
                mes = meses.setdefault(r.data_pagamento.replace(day=1), dict(a_vencer=0, a_apurar=0, pago=0))
                mes['pago'] += r.valor
            quantidade = len(vencimentos) + len(recebimentos)
            demais_recebimentos = None
        else:
            totais = resumo(parcelas)
            meses = {mes: valores for mes, valores in resumo_quatro_meses(parcelas, hoje=hoje).items() if mes < limite}
            quantidade = len(parcelas)
            demais_recebimentos = sum(
                p.valor_real for p in parcelas
                if p.vencimento >= limite and p.valor_real is not None and not p.recebimentos
            )
        contratos_encontrados = {}
        if busca:
            parcelas_do_periodo = parcelas
            if periodo:
                ids = {p.id for p in vencimentos} | {r.parcela_id for r in recebimentos}
                parcelas_do_periodo = [p for p in parcelas if p.id in ids]
            contratos_encontrados = {p.contrato_id: p.contrato for p in parcelas_do_periodo}
        quadros[chave] = {
            'contratos': sorted(contratos_encontrados.values(), key=lambda c: (c.nome_cliente.casefold(), c.codigo)),
            'quantidade': quantidade,
            'meses': dict(sorted(meses.items())),
            'demais_recebimentos': demais_recebimentos,
            'totais': totais,
        }
    return render_template('financeiro/painel_relatorios.html', quadro=quadro,
                           titulo_quadro=titulo_quadro, quadros=quadros, busca=busca,
                           inicio=inicio, fim=fim, periodo=periodo, erro_periodo=erro_periodo)


def resumo_quatro_meses(parcelas, hoje=None):
    hoje = hoje or hoje_local()
    primeiro = hoje.replace(day=1)
    meses = {vencimento_mensal(primeiro, i): dict(pago=0, atrasado=0, a_vencer=0, a_apurar=0) for i in range(4)}
    for parcela in parcelas:
        mes = meses.get(parcela.vencimento.replace(day=1))
        if mes is not None and not parcela.recebimentos:
            if parcela.valor_real is None:
                mes['a_apurar'] += parcela.previsao
            else:
                chave = 'atrasado' if parcela.vencimento < hoje else 'a_vencer'
                mes[chave] += parcela.valor_real
        for recebimento in parcela.recebimentos:
            mes_pago = meses.get(recebimento.data_pagamento.replace(day=1))
            if mes_pago is not None:
                mes_pago['pago'] += recebimento.valor
    return meses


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
    importados = {
        'comodatos' if contrato.modalidade.startswith('comodato_') else 'vendas'
        for contrato in ContratoFinanceiro.query.filter_by(cliente_id=cliente.id)
        .filter(or_(ContratoFinanceiro.codigo.startswith(prefixo),
                    ContratoFinanceiro.codigo.startswith('START-COM-'),
                    ContratoFinanceiro.codigo.startswith('START-VM-')))
    }
    tipo = request.form.get('tipo', 'vendas')
    if tipo not in abas:
        abort(400)

    template = 'financeiro/importar_lancamentos_cliente.html'
    if request.method == 'GET':
        return render_template(template, cliente=cliente, tipo=tipo, importados=importados)

    assinatura = URLSafeTimedSerializer(current_app.secret_key, salt='financeiro-importar-lancamentos-v6')
    if tipo in importados:
        flash('Esse tipo de lançamento já foi importado para este cliente.', 'info')
        return render_template(template, cliente=cliente, tipo=tipo, importados=importados), 409
    token = request.form.get('previa')
    if token:
        try:
            dados = assinatura.loads(token, max_age=1800)
            if (dados['usuario'], dados['cliente'], dados['nome'], dados.get('tipo')) != (current_user.id, cliente.id, cliente.nome, tipo):
                raise BadSignature('A prévia pertence a outro cadastro.')
        except BadSignature:
            flash('A prévia expirou ou o cadastro mudou. Selecione a planilha novamente.', 'danger')
            return redirect(url_for('financeiro.importar_lancamentos_cliente', cliente_id=cliente.id))
        grupos = dados['grupos']
        for numero, grupo in enumerate(grupos, 1):
            if grupo['dados']['modalidade'].startswith('comodato_') and grupo['dados']['base'] is None:
                try:
                    grupo['dados']['base'] = str(dinheiro(request.form.get(f'base_{numero}')))
                except ValueError:
                    flash(f'Informe a base mensal confirmada para o contrato {numero}.', 'danger')
                    return render_template(template, cliente=cliente, tipo=tipo, importados=importados, grupos=grupos,
                                           pendencias=(), previa=token), 400
            fornecedor = request.form.get(f'fornecedor_{numero}', grupo['dados']['fornecedor']).strip()
            if len(fornecedor) > 160:
                flash(f'Informe um fornecedor com até 160 caracteres no contrato {numero}.', 'danger')
                return render_template(template, cliente=cliente, tipo=tipo, importados=importados, grupos=grupos,
                                       pendencias=(), previa=token), 400
            forma = request.form.get(f'forma_pagamento_{numero}', grupo['dados']['forma_pagamento']).strip()
            if len(forma) > 80:
                flash(f'Informe uma forma de pagamento com até 80 caracteres no contrato {numero}.', 'danger')
                return render_template(template, cliente=cliente, tipo=tipo, importados=importados, grupos=grupos,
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
                    return render_template(template, cliente=cliente, tipo=tipo, importados=importados, grupos=grupos,
                                           pendencias=(), previa=token), 400
        try:
            for numero, grupo in enumerate(grupos, 1):
                importar_grupo_cliente(cliente, f'{prefixo}{tipo.upper()}-{numero}', grupo)
            db.session.commit()
        except ValueError as erro:
            db.session.rollback()
            flash(str(erro), 'danger')
            return render_template(template, cliente=cliente, tipo=tipo, importados=importados, grupos=grupos,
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
        grupos, pendencias = ler_lancamentos_cliente(planilha.stream, cliente.nome, abas[tipo])
    except ValueError as erro:
        flash(str(erro), 'danger')
        return render_template(template, cliente=cliente, tipo=tipo, importados=importados), 400

    token = None
    if grupos and not pendencias:
        token = assinatura.dumps(dict(usuario=current_user.id, cliente=cliente.id, nome=cliente.nome, tipo=tipo, grupos=grupos))
    return render_template(template, cliente=cliente, tipo=tipo, importados=importados, grupos=grupos, pendencias=pendencias, previa=token)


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
    return render_template('financeiro/cliente.html',cliente=item,totais=resumo(parcelas))


@bp.get('/lancamentos')
@acesso('consultar')
def lancamentos():
    cliente_id = request.args.get('cliente_id', type=int)
    cadastro = db.session.get(ClienteFinanceiro, cliente_id) if cliente_id is not None else None
    busca_informada = any(request.args.get(campo, '').strip() for campo in (
        'busca', 'cliente_id', 'cliente_legado', 'contrato_id', 'contrato', 'situacao', 'inicio', 'fim',
    ))
    try:
        parcelas = filtros() if busca_informada else []
    except ValueError as erro:
        flash(str(erro),'danger');parcelas=[]
    quitaveis, renegociaveis = set(), set()
    por_contrato = {}
    for parcela in parcelas:
        por_contrato.setdefault(parcela.contrato_id, []).append(parcela)
    contratos_por_cliente = {}
    if not (request.args.get('contrato_id') or request.args.get('contrato')):
        for grupo in por_contrato.values():
            contrato = grupo[0].contrato
            chave = ('cliente_id', contrato.cliente_id) if contrato.cliente_id else ('cliente_legado', contrato.cliente)
            contratos_por_cliente.setdefault(chave, []).append(contrato)
    clientes_com_varios = {chave: contratos for chave, contratos in contratos_por_cliente.items()
                           if len(contratos) > 1}
    contratos_agrupados = {c.id for contratos in clientes_com_varios.values() for c in contratos}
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
    for contrato in {p.contrato for p in parcelas}:
        abertas = [p for p in contrato.parcelas if not p.recebimentos]
        if abertas and all(p.valor_real is not None for p in abertas):
            renegociaveis.add(contrato.id)
            if len(abertas) > 1:
                quitaveis.add(contrato.id)
    eventos = EventoFinanceiro.query.filter(
        EventoFinanceiro.acao == 'mes_sem_cobranca',
        EventoFinanceiro.parcela_id.in_([p.id for p in parcelas]),
    ).order_by(EventoFinanceiro.id.desc()).all() if parcelas else []
    return render_template('financeiro/lancamentos.html', parcelas=parcelas, quitaveis=quitaveis,
        modelos_cliente=modelos_do_cliente(cadastro), cadastro_filtrado=cadastro,
        clientes_com_varios=clientes_com_varios, contratos_detalhados=contratos_detalhados,
        renegociaveis=renegociaveis, previas=previas, busca_informada=busca_informada,
        meses_sem_cobranca=agrupar_meses_sem_cobranca(eventos))


@bp.get('/parcelas/<int:parcela_id>/lancamento')
@acesso('consultar')
def lancamento(parcela_id):
    item=db.get_or_404(ParcelaFinanceira,parcela_id)
    eventos=EventoFinanceiro.query.filter_by(parcela_id=item.id).order_by(EventoFinanceiro.id.desc()).all()
    revogaveis = saldos_revogaveis(item) if item.recebimentos and permitido('receber') else []
    saldos = [dict(chave=f'{p.id}:{p.versao}', numero=p.numero, centavos=int(p.valor_real * 100))
              for p in revogaveis]
    return render_template('financeiro/lancamento.html',p=item,eventos=eventos,seguintes=parcelas_seguintes(item),
                           saldos_revogaveis=saldos)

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
        codigo = request.form.get('codigo')
        nome = request.form.get('nome', '').strip()
        if codigo not in MODELOS_NEGOCIO:
            abort(404)
        if not nome or len(nome) > 80:
            flash('Informe um nome com até 80 caracteres.', 'danger')
        elif any(outro != codigo and normalizar_busca(atual) == normalizar_busca(nome)
                 for outro, atual in nomes.items()):
            flash('Esse nome já está em uso.', 'danger')
        else:
            try:
                db.session.merge(NomeModeloFinanceiro(codigo=codigo, nome=nome))
                db.session.commit()
            except IntegrityError:
                db.session.rollback()
                flash('Esse nome já está em uso.', 'danger')
            else:
                g.pop('nomes_modelos_financeiros', None)
                flash('Nome atualizado.', 'success')
        return redirect(url_for('financeiro.editar_modelos_negocio'))
    return render_template('financeiro/modelos_negocio.html', nomes=nomes)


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


def arquivo_exportacao(cabecalho,linhas,nome, *, titulo_aba=None, aba_adicional=None):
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
        from openpyxl.styles import Font, PatternFill
        workbook=Workbook()
        def preencher_aba(sheet, titulo, colunas, registros):
            sheet.title = titulo[:31]
            sheet.append(colunas)
            for registro in registros:
                sheet.append([seguro(valor) for valor in registro])
            for cell in sheet[1]:
                cell.font=Font(bold=True,color='FFFFFF');cell.fill=PatternFill('solid',fgColor='193055')
            sheet.freeze_panes='A2';sheet.auto_filter.ref=sheet.dimensions
            for column in sheet.columns:
                sheet.column_dimensions[column[0].column_letter].width=min(45,max(15,max(len(str(c.value or '')) for c in column)+2))
            for row in sheet.iter_rows(min_row=2):
                for cell in row:
                    if isinstance(cell.value,float):
                        cell.number_format='#,##0.00'

        preencher_aba(workbook.active, titulo_aba or nome, cabecalho, linhas)
        if aba_adicional:
            sheet = workbook.create_sheet()
            preencher_aba(sheet, *aba_adicional)
            if sheet.title == 'Analítico' and sheet['A1'].value == 'Contrato':
                sheet.column_dimensions['A'].hidden = True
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


@bp.get('/relatorios/exportar')
@acesso('exportar')
def exportar():
    quadro = request.args.get('quadro', '')
    por_modelo = quadro == 'completo'
    args = ({campo: request.args[campo] for campo in (*FILTROS_RELATORIO_GERAL, 'busca') if campo in request.args}
            if por_modelo else request.args)
    operacao = 'venda' if quadro == 'venda_sistema' else quadro or args.get('modalidade', '')
    titulo = nomes_modalidades().get(operacao) or QUADROS_FINANCEIROS.get(quadro)
    nome_operacao = secure_filename(normalizar_busca(titulo)).replace('_', '-')
    sintetico = visao_do_relatorio(args) == 'resumo'
    combinado = request.args.get('formato') == 'xlsx' and request.args.get('abas') == '1'
    try:
        parcelas = filtros(args, carregar_relacoes=True)
        if por_modelo and (sintetico or combinado):
            grupos, total_geral = resumo_geral(parcelas, args)
    except ValueError as erro:
        abort(400, str(erro))
    if sintetico or combinado:
        resumo_cliente = [] if por_modelo else resumo_modelos_do_cliente(
            parcelas, args.get('cliente_id') or args.get('cliente_legado'),
        )
        colunas = [('previsao', 'Previsto'), ('recebido', 'Recebido'), ('aberto', 'A receber'),
                   ('atrasado', 'Em atraso')]
        if request.args.get('quadro', '') in QUADROS_COM_MEDICAO:
            colunas.append(('aguardando', 'Aguardando medição'))
        if any(p.desconto for p in parcelas):
            colunas.append(('desconto', 'Desconto'))
        if any(p.juros for p in parcelas):
            colunas.append(('juros', 'Juros'))
        if resumo_cliente:
            grupos, total_geral = resumo_cliente, resumo(parcelas)
        elif not por_modelo:
            grupos = [(cliente['nome'], cliente['totais']) for cliente in agrupar_clientes_relatorio(parcelas, sintetico=True)]
        linhas_resumo = [[nome, *(totais[chave] for chave, _ in colunas)] for nome, totais in grupos]
        if (por_modelo or resumo_cliente) and linhas_resumo:
            linhas_resumo.append(['Total geral', *(total_geral[chave] for chave, _ in colunas)])
        cabecalho_resumo = ['Modelo de negócio' if por_modelo or resumo_cliente else 'Cliente', *(rotulo for _, rotulo in colunas)]
        if not combinado:
            return arquivo_exportacao(cabecalho_resumo, linhas_resumo, nome_operacao or 'financeiro_sintetico',
                                      titulo_aba='financeiro_sintetico')
    cabecalho=['Contrato', 'Cliente', 'Modelo de negócio', 'Parcela', 'Vencimento', 'Previsão',
                     'Valor real', 'Situação', 'Data pagamento', 'Recebido', 'Registrado por', 'Demonstração',
                     'Fornecedor', 'Forma de pagamento', 'NF', 'Valor mensal de referência', 'Observação', 'Competência', 'Valor total', 'Desconto', 'Juros']
    totais_contratos = {
        contrato.id: resumo_contrato(contrato)['total'] if contrato.previsao_geracao is None else None
        for contrato in {p.contrato for p in parcelas}
    }
    linhas=[]
    for p in parcelas:
        r = p.recebimentos[0] if p.recebimentos else None
        linhas.append([p.contrato.codigo,p.contrato.nome_cliente,nomes_modalidades()[p.contrato.modalidade],
            p.numero,p.vencimento.strftime('%d/%m/%Y'),p.previsao,p.valor_real,
            'Quitada com desconto' if r and p.desconto else SITUACOES_RELATORIO[situacao(p)],
            r.data_pagamento.strftime('%d/%m/%Y') if r else '',r.valor if r else '',r.autor.nome if r else '',
            'Sim' if p.contrato.demonstracao else 'Não',p.contrato.fornecedor,p.contrato.forma_pagamento,p.nota_kit,
            p.contrato.base_mensal,p.observacao or p.contrato.observacao_comercial,p.vencimento.strftime('%m/%Y'),
            totais_contratos[p.contrato_id], p.desconto, p.juros])
    if combinado:
        return arquivo_exportacao(cabecalho_resumo, linhas_resumo, nome_operacao or 'financeiro', titulo_aba='Sintético',
                                   aba_adicional=('Analítico', cabecalho, linhas))
    return arquivo_exportacao(cabecalho, linhas, nome_operacao or 'financeiro', titulo_aba='financeiro')
