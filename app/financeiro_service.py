from calendar import monthrange
from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from app.financeiro_models import ParcelaFinanceira
from app.utils.datas import hoje_local

MODELOS_NEGOCIO = {
    'venda': 'Venda de sistema',
    'venda_avulsa': 'Venda avulsa',
    'manutencao': 'Manutenção',
    'comodato_fixo': 'Comodato fixo',
    'comodato_variavel': 'Comodato variável',
}
MODELOS_LEGADOS = {
    'manutencao_sfv': 'manutencao',
    'manutencao_joao': 'manutencao',
    'adequacao': 'manutencao',
}
MODALIDADES = {
    **MODELOS_NEGOCIO,
    **{antigo: MODELOS_NEGOCIO[atual] for antigo, atual in MODELOS_LEGADOS.items()},
}
ZERO = Decimal('0.00')
FORMAS_PAGAMENTO = ['À vista', 'Parcelado', 'Financiado']
FORNECEDORES = ['Bel Energy', 'Soollar Dist', 'Sou Energy', 'Soollar / Fortlev',
                'Start', 'Edeltec', 'Belenergy / Fortlev']


def dinheiro(texto, opcional=False):
    texto = str(texto or '').strip()
    if not texto and opcional:
        return None
    if ',' in texto:
        texto = texto.replace('.', '').replace(',', '.')
    try:
        valor = Decimal(texto)
        if not valor.is_finite() or valor < 0 or valor > Decimal('999999999999.99'):
            raise ValueError()
        if valor != valor.quantize(Decimal('.01')):
            raise ValueError()
        return valor.quantize(Decimal('.01'))
    except (InvalidOperation, ValueError):
        raise ValueError('Informe um valor monetário válido, positivo ou zero, com até duas casas decimais.')


def data_valida(texto):
    try:
        return date.fromisoformat(texto or '')
    except (ValueError, TypeError):
        raise ValueError('Informe uma data válida.')


def vencimento_mensal(inicial, deslocamento):
    indice = inicial.year * 12 + inicial.month - 1 + deslocamento
    ano, mes = divmod(indice, 12)
    mes += 1
    return date(ano, mes, min(inicial.day, monthrange(ano, mes)[1]))


def adiar_vencimento_mensal(vencimento, referencia):
    meses = (vencimento.year - referencia.year) * 12 + vencimento.month - referencia.month
    if meses >= 0 and vencimento == vencimento_mensal(referencia, meses):
        return vencimento_mensal(referencia, meses + 1)
    return vencimento_mensal(vencimento, 1)


def fator_reajuste_comodato(numero):
    return Decimal('1.01') ** ((numero - 1) // 12)


def percentual_comodato_variavel(numero):
    return Decimal('.70') if numero <= 36 else Decimal('.50')


def previsao_comodato_reajustado(base_inicial, numero):
    valor = (base_inicial * fator_reajuste_comodato(numero) *
             percentual_comodato_variavel(numero)).quantize(Decimal('.01'), rounding=ROUND_HALF_UP)
    return dinheiro(str(valor))


def gerar_parcelas(contrato, vencimentos=None, valores=None, total_variavel=None):
    centavos, sobra = (0, 0)
    if vencimentos and valores is None and contrato.modalidade != 'comodato_variavel':
        centavos, sobra = divmod(int(contrato.valor_total * 100), contrato.quantidade_parcelas)
    for numero in range(1, contrato.quantidade_parcelas + 1):
        valor = contrato.base_mensal
        variavel = contrato.modalidade == 'comodato_variavel'
        if variavel and contrato.previsao_geracao is not None:
            valor = previsao_comodato_reajustado(valor, numero)
        elif variavel:
            percentual = percentual_comodato_variavel(numero)
            if valores is not None:
                valor = valores[numero - 1] * percentual
            elif total_variavel is not None:
                valor = total_variavel * percentual / contrato.quantidade_parcelas
            else:
                valor *= percentual
            valor = valor.quantize(Decimal('.01'), rounding=ROUND_HALF_UP)
        elif valores is not None:
            valor = valores[numero - 1]
        elif vencimentos:
            valor = Decimal(centavos + (numero <= sobra)).scaleb(-2)
        contrato.parcelas.append(ParcelaFinanceira(
            numero=numero, vencimento=vencimentos[numero - 1] if vencimentos else vencimento_mensal(contrato.primeiro_vencimento, numero - 1),
            previsao=valor, valor_real=None if variavel else valor,
        ))


def situacao(parcela, hoje=None):
    hoje = hoje or hoje_local()
    if parcela.recebimentos:
        return 'Pago'
    if parcela.valor_real is None:
        return 'Aguardando apuração'
    if parcela.vencimento < hoje:
        return 'Atrasado'
    if parcela.vencimento == hoje:
        return 'Vence hoje'
    return 'A vencer'


def resumo(parcelas):
    hoje = hoje_local()
    return {
        'previsao': sum((p.previsao for p in parcelas), ZERO),
        'apurado': sum((p.valor_real for p in parcelas if p.valor_real is not None), ZERO),
        'recebido': sum((r.valor for p in parcelas for r in p.recebimentos), ZERO),
        'desconto': sum((p.desconto for p in parcelas), ZERO),
        'juros': sum((p.juros or ZERO for p in parcelas), ZERO),
        'diferenca_recebimento': sum((p.diferenca_recebimento for p in parcelas), ZERO),
        'aberto': sum((p.valor_real for p in parcelas if p.valor_real is not None and not p.recebimentos), ZERO),
        'atrasado': sum((p.valor_real for p in parcelas if p.valor_real is not None and not p.recebimentos and p.vencimento < hoje), ZERO),
        'aguardando': sum(p.valor_real is None and not p.recebimentos for p in parcelas),
    }


def resumo_contrato(contrato):
    valores = resumo(contrato.parcelas)
    pendente = sum((p.previsao for p in contrato.parcelas if p.valor_real is None), ZERO)
    total = contrato.valor_total if contrato.valor_total is not None else valores['previsao']
    descontos_concedidos = sum((p.desconto_concedido or ZERO for p in contrato.parcelas), ZERO)
    soma = valores['apurado'] + pendente + descontos_concedidos - valores['juros']
    return {
        **valores, 'total': total, 'soma_parcelas': soma,
        'divergente': contrato.modalidade != 'comodato_variavel' and total != soma,
    }
