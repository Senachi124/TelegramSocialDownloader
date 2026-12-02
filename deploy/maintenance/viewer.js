import RFB from './core/rfb.js';

const status = document.getElementById('status');
const socket = new URL('ws', location.href);
socket.protocol = 'wss:';
const desktop = new RFB(document.getElementById('screen'), socket.href);
desktop.scaleViewport = true;
desktop.focusOnClick = true;
desktop.addEventListener('connect', () => { status.hidden = true; });
desktop.addEventListener('disconnect', () => {
  status.hidden = false;
  status.textContent = 'Desktop disconnected. Check your staff sign-in, then reopen this page. Another operator or platform may be using the browser.';
});
