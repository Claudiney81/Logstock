"""Importação histórica de contratos e suas parcelas, sem gerar cobranças."""
from collections import defaultdict
from datetime import date, datetime
from io import BytesIO
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile, ZipFile

from openpyxl import Workbook, load_workbook
from openpyxl.utils.exceptions import InvalidFileException

from app.extensions import db
from app.financeiro_importacao import LIMITE_ARQUIVO, chave_cliente
from app.financeiro_models import (
    ClienteFinanceiro, ContratoFinanceiro, ParcelaFinanceira, RecebimentoFinanceiro,
)
from app.financeiro_service import MODELOS_LEGADOS, MODELOS_NEGOCIO, data_valida, dinheiro
from app.utils.busca import normalizar_busca
from app.utils.datas import hoje_local


COLUNAS = {
    'Clientes': ('Cliente', 'CPF/CNPJ'),
    'Contratos': ('Código', 'Cliente', 'Modelo de negócio', 'Situação', 'Base mensal',
                  'Valor total do contrato', 'Fornecedor', 'Forma de pagamento', 'Observação'),
    'Parcelas': ('Código do contrato', 'Número', 'Vencimento', 'Valor previsto', 'Valor real',
                 'Data de pagamento', 'Valor recebido', 'Nota kit', 'Observação'),
}
MODELOS = {normalizar_busca(nome): codigo for codigo, nome in MODELOS_NEGOCIO.items()}
MAX_LINHAS = 20000


def modelo_excel():
    livro = Workbook()
    instrucoes = livro.active
    instrucoes.title = 'Instruções'
    for frase in (
        'Preencha as abas Clientes, Contratos e Parcelas. Mantenha os cabeçalhos.',
        'Clientes: nome obrigatório e único. CPF/CNPJ opcional, preenchido como texto.',
        'Use o mesmo nome do cliente na aba Contratos. Cada cliente listado precisa ter um contrato.',
        'Cadastros existentes com o mesmo nome podem ser reutilizados.',
        'Contratos: código único (texto), cliente, modelo, situação e base mensal obrigatórios.',
        'Modelos: ' + ', '.join(MODELOS_NEGOCIO.values()) + '.',
        'Situações: Quitado ou Em andamento. Use Quitado apenas se todas as parcelas foram pagas.',
        'Nos contratos de valor fixo, a soma das parcelas deve corresponder ao total do contrato.',
        'Se o total de um contrato fixo estiver em branco, ele será calculado pelas parcelas.',
        'Parcelas: informe todas as parcelas do contrato com números consecutivos a partir de 1.',
        'Código (texto), número, vencimento e valor previsto são obrigatórios.',
        'Valor real em branco representa parcela de comodato aguardando medição. Zero é um valor informado.',
        'Para parcela paga, informe valor real, data de pagamento e valor recebido original.',
        'Datas devem ser células de data do Excel ou texto no formato AAAA-MM-DD.',
        'Use valores, sem fórmulas. Cadastros existentes não são sobrescritos.',
    ):
        instrucoes.append([frase])
    instrucoes.column_dimensions['A'].width = 110
    for nome, colunas in COLUNAS.items():
        aba = livro.create_sheet(nome)
        aba.append(colunas)
        aba.freeze_panes = 'A2'
        for coluna in aba[1]:
            aba.column_dimensions[coluna.column_letter].width = max(20, len(coluna.value) + 4)
    for nome, letras in {'Clientes': 'B', 'Contratos': 'A', 'Parcelas': 'A'}.items():
        for letra in letras:
            livro[nome].column_dimensions[letra].number_format = '@'
    saida = BytesIO()
    livro.save(saida)
    saida.seek(0)
    return saida


def ler_lote(arquivo):
    arquivo.seek(0, 2)
    if arquivo.tell() > LIMITE_ARQUIVO:
        raise ValueError('Selecione um arquivo Excel de até 25 MiB.')
    arquivo.seek(0)
    try:
        with ZipFile(arquivo) as zip_excel:
            if sum(item.file_size for item in zip_excel.infolist()) > 128 * 1024 * 1024:
                raise ValueError('A planilha é grande demais para processamento.')
        arquivo.seek(0)
        livro = load_workbook(arquivo, read_only=True, keep_links=False)
        try:
            lote = {}
            total = 0
            for nome, colunas in COLUNAS.items():
                if nome not in livro.sheetnames:
                    raise ValueError(f'A aba {nome} é obrigatória. Use a planilha modelo.')
                aba = livro[nome]
                if (aba.max_row or 0) > MAX_LINHAS + 1 or (aba.max_column or 0) > len(colunas):
                    raise ValueError(f'A aba {nome} excede os limites da planilha modelo.')
                linhas = aba.iter_rows(max_col=len(colunas))
                if tuple(c.value for c in next(linhas, ())) != colunas:
                    raise ValueError(f'Confira os cabeçalhos da aba {nome} com a planilha modelo.')
                lote[nome] = []
                for numero, celulas in enumerate(linhas, 2):
                    if not any(c.value is not None for c in celulas):
                        continue
                    total += 1
                    if total > MAX_LINHAS or numero > MAX_LINHAS + 1:
                        raise ValueError(f'O limite é de {MAX_LINHAS} linhas por importação.')
                    valores = [
                        c.value.date().isoformat() if isinstance(c.value, datetime)
                        else c.value.isoformat() if isinstance(c.value, date)
                        else None if c.value is None else str(c.value)
                        for c in celulas
                    ]
                    if any(c.data_type in ('f', 'e') for c in celulas):
                        valores = None
                    elif any(v is not None and len(v) > 2000 for v in valores):
                        raise ValueError(f'{nome}, linha {numero}. Use até 2.000 caracteres por célula.')
                    lote[nome].append([numero, valores])
            return lote
        finally:
            livro.close()
    except (BadZipFile, InvalidFileException, KeyError, OSError, ParseError, TypeError) as erro:
        raise ValueError('Não foi possível ler o Excel. Confira se o arquivo está íntegro.') from erro


def texto(valor, limite, campo, obrigatorio=False):
    valor = (valor or '').strip()
    if (obrigatorio and not valor) or len(valor) > limite:
        raise ValueError(f'Confira {campo}. O limite é de {limite} caracteres.')
    return valor or None


def validar_lote(lote):
    erros = {}
    clientes, contratos = {}, {}
    documentos = set()
    hoje = hoje_local()
    clientes_locais = defaultdict(list)
    documentos_locais = {}
    for item in ClienteFinanceiro.query.all():
        clientes_locais[chave_cliente(item.nome)].append(item)
        if item.documento:
            documentos_locais[item.documento] = item
    contratos_locais = {codigo.strip().casefold() for codigo, in db.session.query(ContratoFinanceiro.codigo)}

    for linha, valores in lote['Clientes']:
        try:
            if valores is None:
                raise ValueError('Substitua fórmulas e erros do Excel por valores.')
            nome = texto(valores[0], 160, 'o nome do cliente', True)
            doc = texto(valores[1], 22, 'o CPF/CNPJ')
            if doc:
                doc = doc.translate(str.maketrans('', '', './- '))
                if not doc.isascii() or not doc.isdigit() or len(doc) not in (11, 14):
                    raise ValueError('Informe CPF/CNPJ com 11 ou 14 dígitos.')
            chave = chave_cliente(nome)
            if chave in clientes or doc and doc in documentos:
                raise ValueError('Cliente ou CPF/CNPJ repetido na planilha.')
            candidatos = clientes_locais[chave]
            if len(candidatos) > 1:
                raise ValueError('Há mais de um cadastro com esse nome no sistema.')
            existente = candidatos[0] if candidatos else None
            if doc and (doc in documentos_locais and documentos_locais[doc] is not existente
                        or existente and existente.documento != doc):
                raise ValueError('CPF/CNPJ conflita com o cadastro existente.')
            clientes[chave] = (linha, nome, doc, existente)
            if doc:
                documentos.add(doc)
        except ValueError as erro:
            erros['Clientes', linha] = str(erro)

    for linha, valores in lote['Contratos']:
        try:
            if valores is None:
                raise ValueError('Substitua fórmulas e erros do Excel por valores.')
            codigo, nome, modelo, estado, base, total, fornecedor, forma, obs = valores
            codigo = texto(codigo, 80, 'o código', True)
            chave = codigo.casefold()
            if chave in contratos_locais or chave in contratos:
                raise ValueError('Código de contrato já existente no sistema ou na planilha.')
            cliente = chave_cliente(nome or '')
            if cliente not in clientes:
                raise ValueError('Informe um cliente válido da aba Clientes.')
            modelo = MODELOS.get(normalizar_busca((modelo or '').strip()))
            if modelo is None:
                raise ValueError('Selecione um dos cinco modelos da aba Instruções.')
            estado = normalizar_busca((estado or '').strip())
            if estado not in ('quitado', 'em andamento'):
                raise ValueError('Informe Quitado ou Em andamento.')
            contratos[chave] = dict(
                linha=linha, cliente=cliente, quitado=estado == 'quitado', parcelas={},
                campos=dict(codigo=codigo, modalidade=modelo, base_mensal=dinheiro(base),
                             valor_total=dinheiro(total, opcional=True), fornecedor=texto(fornecedor, 160, 'o fornecedor'),
                             forma_pagamento=texto(forma, 80, 'a forma de pagamento'), observacao=obs),
            )
        except ValueError as erro:
            erros['Contratos', linha] = str(erro)

    contratos_com_erros = set()
    for linha, valores in lote['Parcelas']:
        chave = ''
        try:
            if valores is None:
                raise ValueError('Substitua fórmulas e erros do Excel por valores.')
            codigo, numero, vencimento, previsto, real, pago_em, pago, nota, obs = valores
            chave = (codigo or '').strip().casefold()
            if chave not in contratos:
                raise ValueError('Informe um código válido da aba Contratos.')
            parcelas = contratos[chave]['parcelas']
            if not numero or not numero.isascii() or not numero.isdigit() or len(numero) > 5:
                raise ValueError('Informe um número inteiro positivo para a parcela.')
            numero = int(numero)
            if numero < 1 or numero in parcelas:
                raise ValueError('Número de parcela inválido ou repetido nesse contrato.')
            real, pago = dinheiro(real, opcional=True), dinheiro(pago, opcional=True)
            pago_em = data_valida(pago_em) if pago_em else None
            if bool(pago_em) != (pago is not None) or pago_em and (real is None or pago_em > hoje):
                raise ValueError('Confira valor real, valor recebido e data do pagamento.')
            if real is None and not contratos[chave]['campos']['modalidade'].startswith('comodato_'):
                raise ValueError('Informe o valor real para esta modalidade.')
            parcelas[numero] = (
                dict(numero=numero, vencimento=data_valida(vencimento), previsao=dinheiro(previsto),
                     valor_real=real, nota_kit=texto(nota, 80, 'a nota kit'), observacao=obs),
                dict(valor=pago, data_pagamento=pago_em) if pago_em else None,
            )
        except ValueError as erro:
            erros['Parcelas', linha] = str(erro)
            contratos_com_erros.add(chave)

    locais = defaultdict(set)
    if contratos:
        origens = db.session.query(ContratoFinanceiro.cliente, ClienteFinanceiro.nome,
                                   ContratoFinanceiro.modalidade, ParcelaFinanceira.vencimento,
                                   ParcelaFinanceira.previsao).join(
            ParcelaFinanceira, ParcelaFinanceira.contrato_id == ContratoFinanceiro.id
        ).outerjoin(ClienteFinanceiro, ClienteFinanceiro.id == ContratoFinanceiro.cliente_id)
        for nome, cadastro, modalidade, vencimento, previsao in origens:
            locais[chave_cliente(cadastro or nome), MODELOS_LEGADOS.get(modalidade, modalidade)].add(
                (vencimento, previsao)
            )
    usados = set()
    totais = dict(contratado=0, recebido=0, aberto=0)
    for codigo, contrato in contratos.items():
        parcelas = contrato['parcelas']
        campos = contrato['campos']
        cliente = contrato['cliente']
        chave = ('Contratos', contrato['linha'])
        usados.add(cliente)
        assinatura = frozenset((p['vencimento'], p['previsao']) for p, _ in parcelas.values())
        identidade = (cliente, campos['modalidade'])
        soma = sum(p['valor_real'] if p['valor_real'] is not None else p['previsao']
                   for p, _ in parcelas.values())
        if not parcelas or set(parcelas) != set(range(1, len(parcelas) + 1)):
            erros[chave] = 'Informe todas as parcelas em sequência, a partir do número 1.'
        elif codigo in contratos_com_erros:
            erros[chave] = 'Corrija as parcelas deste contrato antes de importar.'
        elif contrato['quitado'] != all(r is not None for _, r in parcelas.values()):
            erros[chave] = 'A situação do contrato não corresponde aos pagamentos das parcelas.'
        elif assinatura & locais[identidade]:
            erros[chave] = 'Possível duplicidade de contrato. Confira o cliente e as parcelas coincidentes.'
        elif campos['modalidade'] != 'comodato_variavel' and campos['valor_total'] not in (None, soma):
            erros[chave] = 'O valor total do contrato deve ser igual à soma das parcelas.'
        else:
            if campos['modalidade'] != 'comodato_variavel' and campos['valor_total'] is None:
                try:
                    campos['valor_total'] = dinheiro(str(soma))
                except ValueError as erro:
                    erros[chave] = str(erro)
                    continue
            locais[identidade].update(assinatura)
            totais['contratado'] += (campos['valor_total'] if campos['valor_total'] is not None
                                     else sum(p['previsao'] for p, _ in parcelas.values()))
            totais['recebido'] += sum(r['valor'] for _, r in parcelas.values() if r)
            totais['aberto'] += sum(p['valor_real'] for p, r in parcelas.values()
                                    if not r and p['valor_real'] is not None)

    for chave in clientes.keys() - usados:
        erros['Clientes', clientes[chave][0]] = 'Vincule o cliente a um contrato válido da aba Contratos.'
    total = sum(map(len, lote.values()))
    return dict(erros=erros, total=total, totais=totais, contratos=contratos,
                clientes=clientes)


def gravar_lote(resultado, usuario_id):
    novos = parcelas = recebimentos = 0
    clientes = {}
    for chave, (_, nome, documento, existente) in resultado['clientes'].items():
        if existente is None:
            existente = ClienteFinanceiro(nome=nome, documento=documento, criado_por=usuario_id)
            db.session.add(existente)
            novos += 1
        clientes[chave] = existente
    for dados in resultado['contratos'].values():
        cliente = clientes[dados['cliente']]
        historico = dados['parcelas']
        contrato = ContratoFinanceiro(
            **dados['campos'], cadastro_cliente=cliente, cliente=cliente.nome, criado_por=usuario_id,
            quantidade_parcelas=len(historico), primeiro_vencimento=historico[1][0]['vencimento'],
        )
        db.session.add(contrato)
        for campos, recebido in historico.values():
            parcela = ParcelaFinanceira(**campos)
            contrato.parcelas.append(parcela)
            parcelas += 1
            if recebido:
                parcela.recebimentos.append(RecebimentoFinanceiro(**recebido, criado_por=usuario_id))
                recebimentos += 1
    return novos, len(resultado['contratos']), parcelas, recebimentos
