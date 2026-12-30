import re
from zipfile import BadZipFile, ZipFile
from xml.etree.ElementTree import ParseError

from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException


LIMITE_ARQUIVO = 25 * 1024 * 1024


def chave_cliente(nome):
    return ' '.join(nome.split()).casefold()


def ler_clientes(planilha):
    planilha.seek(0, 2)
    tamanho = planilha.tell()
    planilha.seek(0)
    if tamanho > LIMITE_ARQUIVO:
        raise ValueError('Selecione um arquivo Excel de até 25 MiB.')

    try:
        with ZipFile(planilha) as arquivo:
            if sum(item.file_size for item in arquivo.infolist()) > 384 * 1024 * 1024:
                raise ValueError('A planilha é grande demais para processamento.')
        planilha.seek(0)
        livro = load_workbook(planilha, read_only=True, data_only=True, keep_links=False)
        try:
            if 'Cadastro' not in livro.sheetnames:
                raise ValueError('A planilha precisa conter a aba Cadastro.')
            aba = livro['Cadastro']
            cabecalho = next(aba.values, ())
            colunas = [
                indice for indice, valor in enumerate(cabecalho, 1)
                if isinstance(valor, str) and chave_cliente(valor) == 'clientes'
            ]
            if len(colunas) != 1:
                raise ValueError('A aba Cadastro precisa ter uma coluna Clientes na primeira linha.')

            coluna = colunas[0]
            nomes, repetidos, invalidos = {}, [], []
            linhas = aba.iter_rows(min_row=2, min_col=coluna, max_col=coluna, values_only=True)
            for numero, (valor,) in enumerate(linhas, 2):
                if valor is None or isinstance(valor, str) and not valor.strip():
                    continue
                if not isinstance(valor, str) or len(valor.strip()) > 160 or valor.startswith(('#REF!', '#N/A')):
                    invalidos.append(numero)
                    continue
                nome = valor.strip()
                chave = chave_cliente(nome)
                if chave in nomes:
                    repetidos.append((numero, nome))
                else:
                    nomes[chave] = (numero, nome)
            return list(nomes.values()), repetidos, invalidos
        finally:
            livro.close()
    except (BadZipFile, InvalidFileException, KeyError, OSError, ParseError) as erro:
        raise ValueError('Não foi possível ler o arquivo Excel. Confira se ele está íntegro.') from erro


def ler_lancamentos_cliente(planilha, nome_cliente, aba_escolhida=None, *, ignorar_abas=()):
    from datetime import date, datetime
    from decimal import Decimal
    from app.financeiro_service import dinheiro
    from app.utils.busca import normalizar_busca
    from app.utils.datas import hoje_local

    planilha.seek(0, 2)
    tamanho = planilha.tell()
    planilha.seek(0)
    if tamanho > LIMITE_ARQUIVO:
        raise ValueError('Selecione um arquivo Excel de até 25 MiB.')

    modalidades = {
        'comodato fixo': 'comodato_fixo', 'comodato variavel': 'comodato_variavel',
        'venda': 'venda', 'venda avulsa': 'venda_avulsa', 'manutencao': 'manutencao',
        'manutencao sfv': 'manutencao_sfv', 'manutencao joao': 'manutencao_joao',
        'adequacao': 'adequacao',
    }

    def data_excel(valor):
        if isinstance(valor, datetime):
            return valor.date().isoformat()
        if isinstance(valor, date):
            return valor.isoformat()
        raise ValueError('data inválida')

    def moeda_excel(valor):
        if isinstance(valor, (int, float)):
            valor = str(Decimal(str(valor)).quantize(Decimal('0.01')))
        return dinheiro(valor, opcional=True)

    grupos, pendencias = [], []
    hoje = hoje_local().isoformat()
    cliente = normalizar_busca(chave_cliente(nome_cliente))
    try:
        with ZipFile(planilha) as arquivo:
            if sum(item.file_size for item in arquivo.infolist()) > 384 * 1024 * 1024:
                raise ValueError('A planilha é grande demais para processamento.')
        planilha.seek(0)
        livro = load_workbook(planilha, read_only=True, data_only=True, keep_links=False)
        try:
            abas = {'venda e manutencao': False, 'comodatos': True}
            encontrou_aba = False
            for aba in livro:
                chave_aba = normalizar_busca(aba.title)
                if chave_aba not in abas or (aba_escolhida and chave_aba != aba_escolhida):
                    continue
                encontrou_aba = True
                if chave_aba in ignorar_abas:
                    continue
                comodato = abas[chave_aba]
                linhas = aba.iter_rows(min_row=1, min_col=5, max_col=18, values_only=True)
                cabecalho = next(linhas, ())
                if not cabecalho or normalizar_busca(cabecalho[0]) != 'cliente':
                    raise ValueError(f'A aba {aba.title} precisa ter Cliente na coluna E.')
                grupo = None
                for linha, valores in enumerate(linhas, 2):
                    if normalizar_busca(chave_cliente(str(valores[0] or ''))) != cliente:
                        grupo = None
                        continue
                    try:
                        if comodato:
                            _, base, modelo, fornecedor, nota, previsto, real, vencimento, _, pagamento, _, pago, _, obs = valores
                            forma = ''
                        else:
                            _, modelo, fornecedor, nota, forma, real, vencimento, _, pagamento, pago, _, _, _, obs = valores
                            base, previsto = real, real
                        modalidade = modalidades[normalizar_busca(str(modelo or '').strip())]
                        previsto = moeda_excel(previsto)
                        valor_real = moeda_excel(real)
                        base = moeda_excel(base) if comodato else None
                        observacao = str(obs or '')
                        data_pg_origem = None
                        valor_pago = moeda_excel(pago) if pagamento else None
                        valor_coluna_p = valor_pago if comodato else None
                        anotacao_pago = comodato and pagamento and re.search(r'\bvalor\s+pago\b', observacao, re.IGNORECASE)
                        valor_anotado = re.fullmatch(
                            r'\s*valor\s+pago\s*[:=]?\s*(?:R\$\s*)?((?:[0-9]{1,3}(?:\.[0-9]{3})+|[0-9]+),[0-9]{2})\s*',
                            observacao, re.IGNORECASE,
                        ) if anotacao_pago else None
                        if valor_anotado:
                            valor_pago = dinheiro(valor_anotado[1])
                        if comodato and pagamento and valor_pago is None:
                            data_pg_origem = pagamento.strftime('%d/%m/%Y') if isinstance(pagamento, date) else str(pagamento)
                            pagamento = None
                        if previsto is None or pagamento and valor_pago is None:
                            raise ValueError('valor da parcela ou do pagamento ausente')
                        if comodato and pagamento and valor_real is None:
                            raise ValueError('pagamento sem valor real da parcela')
                        if not pagamento and not comodato and moeda_excel(pago) not in (None, 0):
                            raise ValueError('valor pago sem data de pagamento')
                        vencimento = data_excel(vencimento)
                        data_pagamento = data_excel(pagamento) if pagamento else None
                        if data_pagamento and data_pagamento > hoje:
                            raise ValueError('data de pagamento futura')
                        conferir_recebido = bool(pagamento and anotacao_pago and not valor_anotado)
                    except (KeyError, ValueError, ArithmeticError):
                        pendencias.append(f'{aba.title}, linha {linha}. Confira modelo, valores e datas.')
                        grupo = None
                        continue
                    dados_comerciais = dict(modalidade=modalidade, fornecedor=str(fornecedor or '')[:160],
                                            forma_pagamento=str(forma or '')[:80])
                    novo_grupo = grupo is None or any(grupo['dados'][campo] != valor
                                                       for campo, valor in dados_comerciais.items())
                    if novo_grupo:
                        grupo = dict(aba=aba.title, origem="comodatos" if comodato else "vendas", inicio=linha, dados=dict(dados_comerciais, base=str(base) if base is not None else None),
                                     parcelas=[], base_informada=False)
                        grupos.append(grupo)
                    grupo['base_informada'] |= base is not None
                    grupo['parcelas'].append(dict(linha=linha, vencimento=vencimento, previsao=str(previsto),
                        valor_real=str(valor_real) if valor_real is not None else None,
                        recebido=str(valor_pago) if valor_pago is not None else None, data_pagamento=data_pagamento,
                        data_pg_origem=data_pg_origem,
                        nota=str(nota or '')[:80], observacao=observacao,
                        conferir_recebido=conferir_recebido,
                        valor_auxiliar=str(valor_coluna_p) if valor_coluna_p is not None else None))
            if not encontrou_aba:
                raise ValueError('A planilha precisa ter a aba Venda e Manutenção ou Comodatos.')
            for grupo in grupos:
                if grupo['dados']['modalidade'] != 'comodato_fixo' or grupo['base_informada']:
                    continue
                previsoes = {parcela['previsao'] for parcela in grupo['parcelas']}
                if len(previsoes) == 1:
                    grupo['dados']['base'] = previsoes.pop()
                    grupo['base_da_previsao'] = True
        finally:
            livro.close()
    except (BadZipFile, InvalidFileException, OSError, ParseError) as erro:
        raise ValueError('Não foi possível ler o arquivo Excel. Confira se ele está íntegro.') from erro
    return grupos, pendencias
