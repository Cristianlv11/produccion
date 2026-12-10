/* Pantallas sin ventanas emergentes (compras, láminas): formularios dentro de la página, preguntas y avisos en la página. */
// Abre un formulario dentro de la página, debajo del título (en lugar de una ventana encima)
function abrirPanel(dlg) {
  const ancla = document.querySelector('.inv > .v-titulo, .inv > .inv-cabeza');
  dlg.classList.add('panel');
  if (ancla && dlg.previousElementSibling !== ancla) ancla.after(dlg);
  if (!dlg.open) dlg.show();
  dlg.scrollIntoView({ behavior: 'smooth', block: 'start' });
}
// Pregunta dentro de la página (Sí / No) en lugar de la ventana del navegador
function preguntar(texto, si = 'Sí, seguir', no = 'No') {
  document.querySelectorAll('.c-pregunta').forEach(x => x.remove());
  return new Promise(res => {
    const d = document.createElement('div');
    d.className = 'c-pregunta'; d.setAttribute('role', 'alertdialog');
    d.innerHTML = '<div class="t"></div><div class="botones"><button type="button" class="inv-btn suave">' + no + '</button><button type="button" class="inv-btn primario">' + si + '</button></div>';
    d.querySelector('.t').textContent = texto;
    const [bNo, bSi] = d.querySelectorAll('button');
    bNo.onclick = () => { d.remove(); res(false); };
    bSi.onclick = () => { d.remove(); res(true); };
    (document.querySelector('.inv') || document.body).appendChild(d);
    d.scrollIntoView({ behavior: 'smooth', block: 'end' }); bSi.focus();
  });
}
// Aviso arriba de la página (verde si salió bien, rojo si no)
function avisar(texto, bien = false) {
  const inv = document.querySelector('.inv') || document.body;
  const d = document.createElement('div');
  d.className = 'c-aviso ' + (bien ? 'ok' : 'mal'); d.setAttribute('role', 'status'); d.textContent = texto;
  inv.prepend(d); d.scrollIntoView({ behavior: 'smooth', block: 'start' });
  setTimeout(() => d.remove(), bien ? 6000 : 12000);
}
// Aviso que se muestra después de recargar la página
function avisarDespues(texto) { try { sessionStorage.setItem('cAviso', texto); } catch (e) {} }
document.addEventListener('DOMContentLoaded', () => {
  let t = null; try { t = sessionStorage.getItem('cAviso'); sessionStorage.removeItem('cAviso'); } catch (e) {}
  if (t) avisar(t, true);
});
