const campoMonetarioFinanceiro = '.fin-workspace input[inputmode="decimal"]:not([data-percentual])';

function formatarCampoMonetario(campo) {
  const texto = campo.value.trim();
  const numeroBrasileiro = /^\d{1,3}(?:\.\d{3})+(?:,\d{1,2})?$/.test(texto);
  const numeroSimples = /^\d+(?:[.,]\d{1,2})?$/.test(texto);
  if (!numeroBrasileiro && !numeroSimples) return;
  const normalizado = numeroBrasileiro ? texto.replaceAll('.', '') : texto.replace('.', ',');
  const [inteiro, centavos = ''] = normalizado.split(',');
  const reais = inteiro.replace(/^0+(?=\d)/, '').replace(/\B(?=(\d{3})+(?!\d))/g, '.');
  const formatado = `${reais},${centavos.padEnd(2, '0')}`;
  if (campo.value !== formatado) {
    campo.value = formatado;
    campo.dispatchEvent(new Event('input', { bubbles: true }));
  }
}

document.addEventListener('focusout', evento => {
  if (evento.target.matches(campoMonetarioFinanceiro)) formatarCampoMonetario(evento.target);
});

document.addEventListener('draft:restored', evento => {
  evento.target.querySelectorAll(campoMonetarioFinanceiro).forEach(formatarCampoMonetario);
});

document.addEventListener('DOMContentLoaded', () => {
  document.querySelectorAll(campoMonetarioFinanceiro).forEach(formatarCampoMonetario);
  document.querySelectorAll('#filtros-lancamentos select[name="situacao"], #filtros-lancamentos select[name="modalidade"]')
    .forEach(campo => campo.addEventListener('change', () => campo.form.requestSubmit()));
  if (!window.bootstrap?.Tooltip) return;
  document.querySelectorAll('.fin-workspace [data-fin-help]').forEach(source => {
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'fin-help no-print';
    button.textContent = 'i';
    button.setAttribute('aria-label', 'Ajuda');
    source.hidden = true;
    const label = source.previousElementSibling;
    const panel = source.closest('.fin-panel');
    const heading = panel?.querySelector('h2');
    if (source.tagName === 'SMALL') {
      const fieldLabel = source.parentElement.querySelector('label');
      (fieldLabel || source.parentElement).append(button);
    } else if (label?.matches('h2, h3')) {
      label.append(button);
    } else if (heading && !source.closest('form')) {
      heading.append(button);
    } else if (source.parentElement.classList.contains('fin-workspace') || source.closest('.fin-directory-intro')) {
      document.querySelector('.fin-head h1')?.append(button);
      if (source.closest('.fin-directory-intro')) source.closest('.fin-directory-intro').hidden = true;
    } else {
      source.before(button);
    }
    const tooltip = new bootstrap.Tooltip(button, {
      title: () => source.textContent.trim(),
      placement: () => window.matchMedia('(max-width: 575px)').matches ? 'bottom' : 'right',
      fallbackPlacements: ['bottom'],
      container: 'body', trigger: 'hover focus',
      customClass: 'fin-help-tooltip', delay: { show: 180, hide: 0 },
    });
    button.addEventListener('keydown', event => {
      if (event.key === 'Escape') { tooltip.hide(); button.blur(); }
    });
    button.addEventListener('click', () => button.focus());
  });
});
document.addEventListener('DOMContentLoaded', () => {
  document.querySelectorAll('[data-fin-cliente-busca]').forEach(configurarBuscaCliente);
});

function configurarBuscaCliente(busca) {
  const campo = busca.querySelector('input');
  const lista = document.getElementById(campo.getAttribute('aria-controls'));
  const normalizar = texto => texto.normalize('NFD').replace(/\p{M}/gu, '').toLowerCase().trim();
  const opcoes = [...lista.querySelectorAll('button')].map(botao => ({
    botao, nome: normalizar(botao.dataset.nome),
  })).sort((a, b) => a.nome.localeCompare(b.nome, 'pt-BR'));
  const seletor = busca.querySelector('select');
  if (seletor) {
    campo.required = seletor.required;
    seletor.classList.add('d-none');
    seletor.required = false;
    busca.querySelector('label').htmlFor = campo.id;
    campo.closest('[data-fin-cliente-campo]').hidden = false;
    const sincronizarCliente = () => {
      campo.value = opcoes.find(({ botao }) => botao.dataset.clienteId === seletor.value)?.botao.dataset.nome || '';
      campo.setCustomValidity('');
      lista.hidden = true;
    };
    sincronizarCliente();
    campo.form.addEventListener('draft:restored', sincronizarCliente);
    campo.addEventListener('input', () => {
      seletor.value = '';
      campo.setCustomValidity(campo.value ? 'Selecione um cliente da lista.' : '');
    });
  }

  function atualizarSugestoes() {
    const termo = normalizar(campo.value);
    const inicio = opcoes.filter(opcao => opcao.nome.startsWith(termo));
    const outras = termo.length > 1
      ? opcoes.filter(opcao => !opcao.nome.startsWith(termo) && opcao.nome.includes(termo))
      : [];
    const sugestoes = [...inicio, ...outras];
    for (const { botao } of opcoes) botao.hidden = true;
    for (const { botao } of sugestoes) {
      botao.hidden = false;
      lista.append(botao);
    }
    lista.hidden = sugestoes.length === 0;
    lista.scrollTop = 0;
  }

  campo.addEventListener('focus', atualizarSugestoes);
  campo.addEventListener('click', () => {
    if (lista.hidden) atualizarSugestoes();
  });
  campo.addEventListener('input', atualizarSugestoes);
  busca.addEventListener('focusout', event => {
    if (!busca.contains(event.relatedTarget)) lista.hidden = true;
  });
  busca.addEventListener('keydown', event => {
    if (event.key === 'Escape' && !lista.hidden) {
      event.preventDefault();
      campo.focus();
      lista.hidden = true;
    }
    if (event.key === 'ArrowDown' && event.target === campo && !lista.hidden) {
      const primeira = lista.querySelector('button:not([hidden])');
      if (primeira) {
        event.preventDefault();
        primeira.focus();
      }
    }
  });
  lista.addEventListener('click', event => {
    const opcao = event.target.closest('button');
    if (!opcao) return;
    campo.value = opcao.dataset.nome;
    if (seletor) {
      seletor.value = opcao.dataset.clienteId;
      campo.setCustomValidity('');
      seletor.dispatchEvent(new Event('change', { bubbles: true }));
    }
    campo.focus();
    lista.hidden = true;
  });
}
