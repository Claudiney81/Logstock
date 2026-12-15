# Levantamento do módulo financeiro

Data: 12/11/2026. Fonte: `Controle de Pagamento- START NOVO.xlsx`, lida sem alterações.

Situação: estrutura das cinco abas, campos, fórmulas principais, listas, validações e relatórios examinados. As decisões operacionais indicadas como pendentes precisam da explicação do responsável. Não foi construído o módulo, alterado banco ou publicado código.

## 1. Escopo acordado com o usuário

- Desenvolver e testar separadamente da produção, com banco próprio.
- Publicar inicialmente apenas no Logi Homologação; produção somente após aprovação.
- Utilizar os dados existentes da planilha para demonstração e testes após a construção.
- Aproveitar o cadastro de usuários existente e acrescentar o perfil `Financeiro`.
- O perfil Financeiro acessará somente o módulo de pagamentos, incluindo cadastros necessários à operação e relatórios desse módulo.
- Inicialmente, colaboradores poderão operar, manipular dados e extrair relatórios. Preparar permissões por operação para futuras restrições ao gerente.
- O gerente terá acesso ao financeiro e aos relatórios. A correspondência entre gerente e perfil atual do sistema ainda precisa ser definida; não presumir que gerente e administrador são a mesma função.
- Verificar a existência da conta de Adonias antes de criar usuário. Essa existência ainda não foi conferida no banco.

## 2. Cadastro da planilha

| Coluna | Conteúdo | Interpretação |
|---|---|---|
| A | Clientes | Lista de nomes; não equivale a cadastro de credenciais |
| C | Forma de Pagamento | À vista, parcelado, financiado e entradas de reserva |
| E | Fornecedor do Kit | Fornecedores e entradas de reserva |
| G | Modelo de Negocio | Comodato fixo, comodato variável, venda, manutenção SFV, venda avulsa, adequação e manutenção João |
| I/J | Número e nome do mês | Apoio às fórmulas, não um cadastro operacional |

A aba contém destaque de duplicidade para nomes de clientes. Entradas como `Reserva 2`, `Reserva 8` etc. precisam ser distinguidas de opções comerciais reais antes da importação. Há variações de grafia em fornecedores; não unificar automaticamente sem conferir.

Os cadastros comerciais acima são diferentes do cadastro de usuários, que já existe no sistema. No código atual, a rota `/registro` exige perfil `admin` e recebe nome, e-mail, senha e perfil. O perfil Financeiro ainda não está entre as opções aceitas.

## 3. Venda e Manutencao

Cada lançamento reúne os seguintes campos:

| Coluna | Campo | Natureza observada |
|---|---|---|
| E | Cliente | Referência comercial |
| F | Modelo de Negocio | Classificação |
| G | Fornecedor do Kit | Referência comercial |
| H | Nota Kit | Informação de nota; significado exato pendente |
| I | Forma de pagamento | Classificação |
| J | Valor da Parcela | Valor previsto/devido registrado |
| K | Vencimento | Data informada |
| L | Dia automatico | `NOW()`, referência de data/hora |
| M | Data Pg | Data informada para baixa |
| N | Valor Pago | Valor recebido informado separadamente |
| O | Status | Fórmula |
| P | Apoio de valor | Referencia J nas fórmulas examinadas |
| Q | Dias | Fórmula de prazo/atraso |
| R | Observação | Texto livre |
| A:D | Competência auxiliar | Mês, nome do mês, ano e combinação, usados nos relatórios |

Foram encontrados lançamentos classificados como venda, manutenção João, manutenção SFV, adequação e venda avulsa. Uma linha não deve ser confundida automaticamente com um contrato: o arquivo não apresenta uma identificação explícita e uniforme de contrato e número de parcela.

## 4. Comodatos

| Coluna | Campo | Natureza observada |
|---|---|---|
| E | Cliente | Referência comercial |
| F | Valor Mensal Bruto do Contrato | Base mensal da previsão |
| G | Modelo de Negocio | Predominantemente comodato fixo ou variável |
| H | Fornecedor do Kit | Referência comercial |
| I | Nota Kit | Informação de nota |
| J | Previsao da Parcela | Estimativa preservada |
| K | Valor da Parcela | Valor real informado após leitura, conforme explicação do usuário |
| L | Vencimento | Data informada |
| M | Dia automatico | `NOW()` |
| N | Data Pg | Data informada para baixa |
| O | Status | Fórmula |
| P | Apoio de valor | Referencia K nas fórmulas examinadas |
| Q | Dias | Fórmula |
| R | Observação | Texto livre |
| A:D | Competência auxiliar | Apoio aos relatórios |

Nesta aba não há uma coluna de valor pago separada como existe em venda/manutenção. Portanto, não é possível concluir só pelo arquivo que o valor real cobrado e o efetivamente recebido sejam sempre iguais. Há observações com divergências de pagamento.

### Comodato variável

Regra explicada pelo usuário e confirmada em exemplos da planilha:

- Parcelas 1 a 36: previsão de 70% da base mensal bruta.
- Da parcela 37 até o final: previsão de 50% da base mensal bruta.
- Após a leitura do consumo, informar o valor real em K, mantendo a previsão em J.

Exemplo: Thiago Comoti Borges tem base mensal de R$ 1.540,00. A previsão é R$ 1.078,00 nas primeiras 36 linhas de parcelas e R$ 770,00 da 37ª em diante. Há valores reais de R$ 1.057,07 e R$ 1.036,52, distintos da estimativa.

Não interpretar o percentual como aplicado ao valor total de todos os anos do contrato: a coluna da base é explicitamente mensal. A fórmula que transforma consumo em cobrança real não está demonstrada por campos de leitura, tarifa ou consumo nesta estrutura. Os valores reais aparecem como lançamentos.

### Comodato fixo

Há contratos com previsão constante antes e depois da 37ª linha de parcela. Exemplos examinados: R$ 350,00 e R$ 500,00 mensais. Não aplicar a redução do variável a esses contratos sem confirmação.

Há exemplos com previsão e valor da parcela diferentes mesmo no fixo. A explicação de descontos, taxas ou ajustes permanece pendente.

## 5. Status e contagem de dias

As fórmulas principais implementam:

1. Sem vencimento: status vazio.
2. Com vencimento e data de pagamento preenchida: `Pago`.
3. Sem pagamento e vencimento maior ou igual à referência atual: `A vencer`.
4. Sem pagamento e vencimento menor que a referência atual: `Atrasado`.

Para dias, a fórmula retorna zero quando pago, data atual menos vencimento quando atrasado e vencimento menos data atual quando a vencer.

Limitações observadas:

- `NOW()` inclui hora. Comparar diretamente com uma data sem hora pode marcar uma parcela como atrasada durante o próprio dia do vencimento e gerar dias fracionados. Definir no sistema a regra por dia civil.
- Data de pagamento basta para marcar quitação; a fórmula não compara valores nem calcula saldo residual.
- Não há estado automático de pagamento parcial, cancelamento, renegociação ou aguardo de leitura.
- Não há data automática de pagamento: ela é diferente da coluna de dia automático.

## 6. Relatórios existentes

As duas abas de relatório apresentam:

- Referência de data atual e competência.
- Valores a vencer no mês atual e dois meses seguintes.
- Total a vencer.
- Demais recebimentos fora dos três meses exibidos, calculados por diferença.
- Valores atrasados.
- Total das vendas/lançamentos.
- No comodato, total adicional de projeção.

### Como os valores são obtidos

- Venda/manutenção: agrupamentos mensais usam o valor da parcela J; os totais por status usam a coluna auxiliar P, que referencia J.
- Comodato: agrupamentos mensais usam a previsão J; os totais por status usam P, que referencia o valor real K.
- Essa diferença mistura previsão e valor real no relatório de comodatos. `Demais Recebimentos`, calculado por subtração, pode misturar bases diferentes e precisa de definição antes de ser reproduzido.
- `Relatorios Vendas e Manut!AA42` referencia `Venda e Manutencao!J1199`.
- `Relatorio Comodatos!AB43` referencia `Comodatos!K12709`, cuja fórmula soma K2:K12708.
- `Relatorio Comodatos!AB53` referencia `Comodatos!J12709`, cuja fórmula soma J2:J12708.
- O total da coluna K não tem filtro de pagamento nessa soma. O rótulo não deve ser tratado como total recebido.

Não identifiquei uma aba específica de relatório de recebidos por período. Esse relatório foi solicitado pelo usuário e integra o escopo do novo módulo, embora a planilha já permita consultar linhas com status Pago.

### Problemas que não devem ser copiados

- Os próximos meses são obtidos somando 1 e 2 ao número do mês, sem normalizar o ano. Há competência armazenada como `13 - 2026`.
- Fórmulas mensais `SUMIF` usam intervalos de critérios amplos como D:R e intervalos de soma de uma coluna. O agrupamento do sistema deve consultar competência e status explicitamente.
- Totais dependem de linhas fixas. Na importação, excluir linhas de totalização para evitar dupla contagem.
- Valores armazenados no XLSX são resultados da última gravação do Excel. A leitura não recalculou a pasta; não representam automaticamente a posição financeira de hoje.

## 7. Integridade e situações especiais

Foram encontrados erros armazenados `#N/A`, `#REF!` e `#VALUE!`. Parte dos `#N/A` decorre da tentativa de buscar o nome do mês quando a competência auxiliar contém `-`; não significa necessariamente que a parcela comercial esteja errada.

Também há:

- Observações de nota cancelada, falta de comprovante e pagador com nome diferente do cliente.
- Conversão de comodato em venda e valores incorporados à compra.
- Acordo de valores em aberto e retirada do sistema, com divisão em novas parcelas.
- Valor real igual a zero em alguns lançamentos, inclusive com data de pagamento.
- Parcelas futuras sem valor real e alguns contratos sem vencimentos preenchidos.
- Diferenças de implementação da redução de percentual: em um exemplo, o valor bruto F é alterado para produzir a previsão menor; em outro, a mudança aparece depois da 37ª linha. Não corrigir o histórico por suposição.
- Filtro em venda/manutenção termina na linha 943, embora existam lançamentos classificados depois dela. A extração não pode depender apenas do filtro visível.
- Validação isolada `Pendente,Pago` em K31 de venda/manutenção, apesar de K ser a coluna de vencimento; não generalizar isso como regra.
- Formatação e fórmulas auxiliares se estendem muito além dos lançamentos reais, especialmente em comodatos.

## 8. Proposta de funcionamento a validar antes da construção

- Separar cadastros comerciais, contrato, parcelas previstas, apuração do valor real e recebimentos.
- Manter previsão e valor real distintos. Ausência de apuração não deve ser confundida com valor real zero.
- Registrar número da parcela e duração do contrato para aplicar a transição 36/37 sem depender da posição na tela.
- Distinguir relatórios de previsão, valores reais devidos e recebimentos; apresentar os totais com esses nomes.
- Calcular prazo por data, com indicação explícita de vencimento hoje, dias a vencer e dias de atraso.
- Preparar permissões para cadastros, lançamentos, alterações, baixas, cancelamentos, relatórios e exportações, inicialmente liberadas ao Financeiro conforme solicitado.
- Proteger o acesso também nas rotas e exportações, além dos menus.
- Proposta de rastreabilidade: guardar autor e data das alterações e baixas.
- Importar com identificação de origem (aba e linha) e prevenção de duplicidade, preservando os valores e observações originais.

Esses itens são propostas de implementação, não funcionalidades comprovadamente existentes na planilha.

## 9. Esclarecimentos necessários

1. O valor real será digitado após cálculo externo ou o sistema deverá calculá-lo? Se calcular, qual é a fórmula de consumo, tarifa, descontos e percentual?
2. Os 70%/50% também entram no cálculo da cobrança real ou apenas na previsão?
3. Qual a duração de cada contrato? Há prazo padrão, reajustes e exceções? A contagem das 36 parcelas pode reiniciar ou ser suspensa?
4. No comodato fixo existe alguma redução após 36 parcelas? Como explicar diferenças entre previsão e valor real?
5. Há pagamento parcial, múltiplos recebimentos, desconto de quitação, juros ou multa? Quem define a quitação quando o recebido difere do devido?
6. Parcela vencida sem leitura deve aparecer como cobrança em atraso pelo estimado ou como pendência de apuração?
7. O que significa `Nota Kit` em cada operação e como tratar cancelamentos, troca para venda e renegociações?
8. Quais perfis atuais correspondem ao gerente e quais acessos ele deve manter fora do financeiro? A inclusão de Financeiro não deve retirar funções existentes por engano.

## 10. Validação em homologação

Após resolver as regras pendentes e construir o módulo:

- Importar cópia dos dados, preservando a planilha original.
- Conferir amostras de comodato variável nas parcelas 36 e 37, fixo, venda e manutenção.
- Conferir previsão versus real, parcelas sem leitura, valor zero, baixa e situações de acordo/cancelamento.
- Testar virada de mês/ano, vencimento hoje e contagem de atraso.
- Comparar totais por cliente, competência e situação, explicando diferenças decorrentes dos problemas da planilha.
- Testar acesso direto às demais rotas com o perfil Financeiro e exportação de relatórios.
- Confirmar a conta de Adonias e testar sem alterar credenciais de produção.
- Publicar em produção apenas após aprovação do usuário e backup atualizado.
