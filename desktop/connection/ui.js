const ui = window.homaConnection;
const address = document.querySelector('#address');
const statusMessage = document.querySelector('#status');

function render(state) {
  if (!address.dataset.edited) address.value = state.address;
  for (const item of document.querySelectorAll('input,button')) item.disabled = state.busy;
  statusMessage.textContent = state.message;
  statusMessage.classList.toggle('error', state.isError);
}

ui.onState(render);
ui.read().then(render);
address.addEventListener('input', () => { address.dataset.edited = 'yes'; });
document.querySelector('#server-form').addEventListener('submit', event => {
  event.preventDefault();
  void ui.connect(address.value.trim());
});
document.querySelector('#resume').addEventListener('click', () => { void ui.resume(); });
document.querySelector('#sample').addEventListener('click', () => { void ui.sample(); });
