(() => {
  const tabela = document.getElementById('parcelas-edicao');
  const form = tabela.closest('form');
  const corpo = tabela.tBodies[0];
  const todas = form.querySelector('#todas');
  const itens = [...corpo.querySelectorAll('[name=selecionadas]:enabled')];
  const adicionar = form.querySelector('#adicionar-parcela');
  const salvar = form.querySelector('#salvar-acordo');
  const motivo = form.querySelector('#motivo-renegociacao');
  const resumo = form.querySelector('#resumo-selecao');
  const novas = [];
  const removidas = new Set();
  const moeda = new Intl.NumberFormat('pt-BR', {style: 'currency', currency: 'BRL'});
  const reais = cents => moeda.format(cents / 100);
  const selecionadas = () => itens.filter(item => item.checked);

  function atualizar() {
    const marcadas = selecionadas();
    const saldo = marcadas.reduce((s, item) => s + Number(item.dataset.centavos), 0);
    const valores = [...form.querySelectorAll('[name=valor]:enabled')];
    let soma = 0;
    let valido = true;
    for (const campo of valores) {
      const texto = campo.value.trim();
      const valor = Number(texto.includes(',') ? texto.replaceAll('.', '').replace(',', '.') : texto);
      if (!Number.isFinite(valor) || valor <= 0) valido = false;
      else soma += Math.round(valor * 100);
    }
    const datas = [...form.querySelectorAll('[name=vencimento]:enabled')].map(c => c.value);
    const foraDeOrdem = datas.some((d, i) => i && d && d < datas[i-1]);
    todas.checked = itens.length > 0 && marcadas.length === itens.length;
    todas.indeterminate = marcadas.length > 0 && !todas.checked;
    adicionar.disabled = !marcadas.length || valores.length >= 600;
    const semDestino = marcadas.length > 0 && marcadas.length === removidas.size;
    motivo.disabled = !marcadas.length;
    motivo.parentElement.hidden = motivo.disabled;
    salvar.disabled = semDestino || !marcadas.length || !valido || soma !== saldo || foraDeOrdem || datas.includes('');
    let aviso = '';
    if (semDestino) aviso = 'Selecione outra parcela para receber o saldo.';
    else if (foraDeOrdem) aviso = 'Ordene os vencimentos.';
    else if (soma < saldo) aviso = 'Falta distribuir ' + reais(saldo);
    else if (soma > saldo) aviso = 'Excesso de ' + reais(soma - saldo);
    resumo.textContent = marcadas.length
      ? 'Selecionadas: ' + marcadas.length + ' · Saldo: ' + reais(saldo) + ' · Soma: ' + reais(soma) + (aviso ? ' · ' + aviso : '')
      : 'Nenhuma parcela selecionada';
  }

  function aplicarSelecao() {
    for (const item of itens) {
      const linha = item.closest('tr');
      if (!item.checked) removidas.delete(item);
      const excluir = removidas.has(item);
      linha.classList.toggle('table-danger', excluir);
      linha.querySelector('[name=removidas]').disabled = !excluir;
      const botao = linha.querySelector('[data-remover-parcela]');
      botao.textContent = excluir ? 'Desfazer remoção' : 'Remover parcela';
      botao.setAttribute('aria-label', botao.textContent + ' ' + botao.dataset.numero);
      botao.setAttribute('aria-pressed', String(excluir));
      for (const campo of linha.querySelectorAll('[name=valor], [name=vencimento]')) {
        campo.disabled = !item.checked || excluir;
      }
    }
    atualizar();
  }

  form.addEventListener('change', evento => {
    const alvo = evento.target;
    if (alvo !== todas && alvo.name !== 'selecionadas') return;
    if (alvo === todas) itens.forEach(i => i.checked = todas.checked);
    if (!selecionadas().length) {
      novas.splice(0).forEach(linha => linha.remove());
      motivo.value = '';
    }
    aplicarSelecao();
  });
  form.addEventListener('input', evento => {
    if (['valor', 'vencimento'].includes(evento.target.name)) atualizar();
  });
  adicionar.onclick = () => {
    const linha = form.querySelector('#nova-parcela').content.firstElementChild.cloneNode(true);
    novas.push(linha);
    corpo.append(linha);
    linha.querySelector('input').focus();
    atualizar();
  };
  corpo.addEventListener('click', evento => {
    const botao = evento.target.closest('[data-remover-parcela]');
    if (!botao) return;
    const linha = botao.closest('tr');
    const item = linha.querySelector('[name=selecionadas]');
    const painel = tabela.parentElement;
    const posicao = painel.scrollTop;
    if (!item) {
      novas.splice(novas.indexOf(linha), 1);
      linha.remove();
    } else if (removidas.has(item)) {
      removidas.delete(item);
    } else {
      item.checked = true;
      removidas.add(item);
    }
    aplicarSelecao();
    painel.scrollTop = posicao;
  });
  window.addEventListener('pageshow', aplicarSelecao);
  aplicarSelecao();
})();
