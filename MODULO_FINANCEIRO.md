# Módulo financeiro — demonstração local

Primeira versão para validação. Não publicada em homologação ou produção.

## Organização da rotina

- Painel: visão dos valores, negociações recentes e registros do usuário logado.
- Cadastros: clientes, fornecedores do kit e formas de pagamento.
- Negociações: contratos de venda, manutenção e comodato, com busca.
- Registrar negociação: entrada para cliente já cadastrado ou novo cliente;
  o responsável pelo registro é o usuário autenticado.
- Lançamentos: apuração de valores e registro dos recebimentos das parcelas.
- Consultas: busca por cliente, documento, contrato, nota kit, modelo de negócio,
  responsável pelo registro da negociação, situação e vencimento.
- Relatórios: valores a receber, previsão, atrasos e recebimentos por período.
- Exportações: tela própria para clientes, contratos e parcelas/pagamentos,
  em CSV ou Excel. Valores monetários são células numéricas no Excel.

Cadastros de fornecedores e formas de pagamento permitem inclusão e
inativação/reativação. Inativar retira as sugestões de novas negociações,
preservando o texto das negociações antigas. A digitação livre permanece
disponível no registro comercial para atender novas condições.

## Abrir

Execute `abrir_financeiro_demo.bat` e acesse
`http://127.0.0.1:5051/financeiro-demo/entrar`.
O acesso automático existe exclusivamente no inicializador local de demonstração,
vinculado a `127.0.0.1`. Não faz parte das rotas normais da aplicação.

O banco é `instance/financeiro_demonstracao.db`, separado de `logistock.db`.
A primeira execução lê o arquivo `Controle de Pagamento- START NOVO.xlsx`
da Área de Trabalho, sem salvá-lo ou modificá-lo. Execuções seguintes preservam
os lançamentos realizados. Não há limpeza automática do banco.

## Contrato usado

Cliente Thiago Comoti Borges, código `DEMO-THIAGO-001`.
As 168 parcelas correspondem ao bloco de linhas 516–683 da aba Comodatos.
Essa quantidade foi inferida da planilha e deve ser conferida com o contrato assinado.
Base mensal: R$ 1.540,00. Previsão de R$ 1.078,00 nas parcelas 1–36 e
R$ 770,00 nas parcelas 37–168. Valores, notas, observações e vencimentos
históricos foram copiados. Como o usuário confirmou quitação integral no
comodato, linhas com data de pagamento e valor real geram recebimento igual
ao valor real. O arquivo original permanece intacto.

`simular_financeiro.py` apurou a parcela 18 em R$ 1.036,52, mantendo a previsão
de R$ 1.078,00, e registrou recebimento integral em 13/11/2026.
É um pagamento antecipado de demonstração: o vencimento dessa parcela é
10/12/2026. A observação e o histórico identificam a simulação.
O script evita repetir esse lançamento em execuções posteriores.

Relatórios CSV, PDF e capturas de tela estão em
`instance/relatorios_financeiro_demo/`. Os arquivos são retratos do momento
em que foram gerados; relatórios atualizados podem ser obtidos pela tela.

## Regras implementadas

- Cadastro próprio de clientes: nome/razão social, CPF/CNPJ opcional, telefone,
  e-mail, endereço, observações e situação ativo/inativo. Dados ausentes na
  planilha permanecem em branco, sem informações inventadas.
- Tela do cliente reúne seus contratos, lançamentos e valores a receber.
  Novos contratos selecionam um cliente ativo do cadastro, em vez de nome livre.
- Menu Lançamentos permite selecionar o cliente, consultar as parcelas e abrir
  uma tela própria para apuração e recebimento.
- Cadastro de novo cliente tem o botão Salvar e criar contrato, que já seleciona
  o cliente no formulário seguinte. Código do contrato opcional, gerado pelo
  sistema quando não informado.
- Campos comerciais seguem a planilha: modelo de negócio, fornecedor do kit,
  nota kit inicial, forma de pagamento, valor mensal bruto/valor da parcela,
  prazo, primeiro vencimento e observação. Inclui manutenção SFV e manutenção
  João. Sugestões de fornecedor e pagamento não impedem novos textos; entradas
  Reserva da planilha não viraram opções comerciais.
- Cada parcela em aberto permite ajustar vencimento, nota kit e observação,
  com motivo e histórico, sem recalcular os valores nem as demais parcelas.
  Data de referência, competência, situação e dias são calculados na tela.
- Usuário logado identificado pelo nome e perfil. Recebimentos, histórico e
  exportação mostram o responsável pela operação.
- Contrato com cliente, código único, modalidade, fornecedor, forma de pagamento,
  quantidade de parcelas, primeiro vencimento, base mensal e observações.
- Valor total do contrato/serviço opcional e informativo: não recalcula parcelas.
- Comodato variável: previsão de 70% até a 36ª e 50% da 37ª até o final.
  Valor real informado mensalmente, já final, sem reaplicar percentuais.
- Comodato fixo, venda, manutenção, adequação e venda avulsa: parcelas geradas
  com o valor informado no contrato, sem a regra de redução do variável.
- Vencimentos mensais preservam o dia original. Meses menores usam o último
  dia disponível, retornando ao dia original nos meses seguintes.
- Ausência de valor real é diferente de zero e aparece como aguardando apuração.
  Parcelas nessa situação mostram os dias após vencimento, mas não entram
  como dívida apurada ou atraso monetário. Regra inicial para validação.
- Baixa integral pelo valor real; impede duplicidade e pagamento futuro.
  Esta primeira versão não oferece pagamento parcial em nenhuma modalidade.
  As condições de recebimento de venda/manutenção ainda precisam de validação
  antes de ampliar as regras.
- Valores já recebidos ficam bloqueados para alteração. Ajustes anteriores ao
  recebimento exigem motivo quando já existe apuração.
- Histórico de autor, data e valores anteriores/novos. Formulários com CSRF;
  versão da parcela protege contra operações simultâneas sobre dados antigos.
- Relatórios filtrados por contrato, modalidade, situação e período. Cobranças
  usam vencimento; recebimentos usam data do pagamento. Totais de previsão,
  real apurado, recebido, aberto, atrasado e quantidade sem apuração separados.
- Filtro adicional por cliente e relatório Valores reais a receber, que exclui
  parcelas pagas e previsões ainda não apuradas. Resumos por cliente e mês.
- Exportação CSV compatível com Excel e impressão/PDF pelo navegador.

## Acesso e ativação

O módulo normal fica desabilitado por padrão. O inicializador de demonstração
o habilita apenas em sua própria aplicação. Para o futuro ambiente de homologação,
configurar `FINANCEIRO_HABILITADO=1` e banco próprio; não usar o inicializador
de demonstração como servidor de produção.

O novo perfil `financeiro` acessa apenas o módulo e logout; acesso direto às
outras rotas é bloqueado. Admin tem acesso financeiro quando o módulo está ativo.
O código também reconhece o perfil `gerente`, sem converter usuários existentes
nem presumir que supervisor/engenheiro equivalem a gerente. A correspondência
com os usuários reais permanece pendente. Nenhuma conta de Adonias foi criada
ou alterada.

As operações consultar, cadastros, contratos, apurar, receber, relatórios e exportar são
verificadas separadamente. `FINANCEIRO_PERMISSOES` permite configurar o conjunto
de operações por perfil. Nesta versão, os perfis financeiros têm todas elas.

As novas tabelas usam a criação de schema já existente em `create_app`.
Antes da publicação, revisar a migração e o processo de backup de homologação.
Não foi executada atualização de schema em banco operacional.

## Verificação

25 testes de financeiro, estoque e datas de notas passaram.
O teste financeiro inclui parcelas 36/37, fim de mês, virada de ano, zero,
apuração e recebimento integral, duplicidade, datas futuras, CSRF,
restrições de acesso, filtro por data do recebimento, valor total opcional
e alterações concorrentes com versão antiga.
Também cobre o fluxo cadastro de cliente/contrato/recebimento/relatório,
CPF/CNPJ duplicado, cliente inativo, identificação do autor e restrições de cadastro.
Também cobre continuidade após novo cadastro, campos da planilha, código
automático e edição dos dados da parcela com preservação de valores e histórico.

O teste de continuidade no navegador criou o cliente fictício
`Cliente de teste - Continuidade` e o contrato `DEMO-CONTINUIDADE-001`,
manutenção SFV, duas parcelas de R$ 500,00, fornecedor Start e nota NF-DEMO.
Esse contrato está disponível para testar novos lançamentos no banco de demonstração.

Validação no Chrome em computador e tela de celular, exportação PDF,
filtros, cadastro e ficha do cliente, seleção do cliente no contrato,
lançamentos e valores a receber, sem erros JavaScript. Bootstrap 5.3.0 disponível localmente
nas telas financeiras; ícones do cabeçalho ainda podem depender da internet.

## Próximas validações operacionais

Conferir duração do contrato com o documento assinado; definir o perfil real
do gerente; validar pagamentos de venda/manutenção; definir cancelamento,
estorno, renegociação e ajustes de prazo; revisar os cadastros comerciais
antes de importação em lote. Esta demonstração não importa os demais clientes.
