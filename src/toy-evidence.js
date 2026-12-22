import { t } from './i18n.js';

// A second modal keeps the work and its scroll position underneath the full-size screenshot.
function showScreenshot(thumbnail) {
  const viewer = document.createElement('dialog');
  viewer.className = 'toy-screenshot';
  viewer.setAttribute('aria-label', thumbnail.alt);
  const close = document.createElement('button');
  close.type = 'button';
  close.textContent = '×';
  close.setAttribute('aria-label', t('poem.close'));
  const image = new Image();
  image.src = thumbnail.src;
  image.alt = thumbnail.alt;
  viewer.append(close, image);
  document.body.append(viewer);
  viewer.addEventListener('click', () => viewer.close());
  viewer.addEventListener('keydown', event => event.stopPropagation());
  const work = document.querySelector('#work-dialog');
  const dismiss = () => viewer.close();
  work.addEventListener('close', dismiss);
  window.addEventListener('popstate', dismiss);
  viewer.addEventListener('close', () => {
    window.removeEventListener('popstate', dismiss);
    work.removeEventListener('close', dismiss);
    viewer.remove();
  });
  viewer.showModal();
}

export function renderToyEvidence(container, urls) {
  container.replaceChildren(...urls.map((url, index) => {
    const button = document.createElement('button');
    button.type = 'button';
    button.setAttribute('aria-haspopup', 'dialog');
    const image = new Image();
    image.alt = t('evidence.image', { n: index + 1 });
    image.loading = 'lazy';
    image.src = url;
    button.append(image);
    button.addEventListener('click', () => showScreenshot(image));
    return button;
  }));
}
