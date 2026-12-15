# Comparação entre planilha e Financeiro

Data: 13/11/2026. Análise somente de leitura da planilha original e revisão do código atual. Não foram importados nem alterados registros financeiros nesta auditoria.

Fonte: Controle de Pagamento- START NOVO.xlsx, cinco abas. Valores salvos no Excel não foram recalculados. Contagens abaixo são linhas com cliente preenchido, não quantidade de contratos distintos.

## Coberto

- Clientes, fornecedores próprios do Financeiro e formas de pagamento; inclusão e ativação/inativação.
- Venda, venda avulsa, manutenção SFV/João e adequação: parcelas mensais de valor informado.
- Comodato atual: previsão de 70% nas parcelas 1–36 e 50% da 37 em diante, sobre a base original. Valor real separado, informado após leitura.
- Numeração de parcelas, nota kit, vencimento, observação e ajuste individual de parcelas não pagas.
- Recebimento integral, data de pagamento, bloqueio de duplicidade, histórico e responsável.
- Consultas sem acentos; filtros de cliente, contrato, modalidade, situação e período.
- Separação entre estimativa, real apurado, recebido e saldo apurado em aberto.
- Exportação CSV/Excel e impressão/PDF com marca START.
- Perfil Financeiro restrito ao módulo.

## Parcial ou diferente da planilha

1. **Comodato fixo:** há 528 linhas classificadas como Comodato Fixo na planilha, além de 2.426 de Comodato Variavel. O seletor atual oferece apenas Comodato com a regra 70%/50%, conforme simplificação solicitada. Portanto, não cobre todos os contratos históricos. É possível manter o nome único e criar uma escolha separada da regra de previsão, após validação operacional.
2. **Venda/manutenção e recebimentos:** a planilha tem Valor da Parcela e Valor Pago separados. O sistema exige recebimento integral igual ao real apurado; não admite diferença nem saldo parcial. A existência de colunas distintas não prova que todo lançamento seja parcial, mas requer validação.
3. **Relatórios:** a planilha destaca mês atual, dois meses seguintes e demais valores. O sistema permite filtros por período, mas não reproduz esse quadro automático. O relatório atualmente simplificado lista mês, parcela, previsto, aberto e recebido por contrato; não apresenta data exata de vencimento, valor real e situação por linha. Esses dados continuam nas consultas e exportações.
4. **Data em relatório de recebimentos:** o filtro do servidor usa corretamente a data de pagamento, mas a coluna Mês do modelo simplificado usa o vencimento. Um pagamento antecipado pode aparecer em competência diferente da data usada pelo filtro. Precisa separar os dois conceitos no documento.
5. **Dias:** o status é calculado, mas a contagem de dias para vencer/em atraso não está em destaque na tela simplificada de lançamento nem no PDF atual.
6. **Cadastros compartilhados:** fornecedores e clientes do Financeiro não são integrados automaticamente aos cadastros do Estoque.
7. **Estrutura de contratos:** a planilha não identifica de forma uniforme contratos e números de parcelas. O sistema exige contrato para gerar parcelas; conversão dos lançamentos históricos exige conciliação, não agrupamento automático por nome.

## Não implementado

- Cancelamento de nota/parcela/contrato com efeito financeiro próprio.
- Estorno de recebimento e reabertura de parcela paga.
- Renegociação, substituição de parcelas e conversão de comodato em venda.
- Mudança do prazo do contrato depois de criado, com preservação do histórico.
- Importação geral das cinco abas. O inicializador de demonstração importa somente um exemplo específico e usa banco separado.

Há observações na planilha sobre nota cancelada, acordo e retirada de equipamento com divisão do saldo em quatro parcelas. Texto livre no sistema não executa esses efeitos financeiros.

## Validação executada

18 testes financeiros passaram nesta auditoria. Cobrem geração e transição 36/37, 181 parcelas, apuração, quitação integral, duplicidade, busca sem acentos, filtros, permissões e outras validações. Isso não significa validação completa dos dados da planilha ou de todas as combinações de impressão.

## Conclusão

A rotina principal de comodato variável está coberta. A planilha inteira ainda não está coberta. Prioridades: regra dos comodatos fixos; condições de pagamento em vendas/manutenções; cancelamento/estorno/acordos; data de pagamento versus competência no relatório; migração conciliada dos dados.
