// The sidebar's two buttons: collapse to icons (remembered in this browser)
// and, on a phone, open the menu. Plain script, no dependencies.
(() => {
	const shell = document.querySelector('.shell');
	if (!shell) return;
	const KEY = 'docwiki.sidebar.collapsed';
	try {
		if (localStorage.getItem(KEY) === '1') shell.classList.add('collapsed');
	} catch {}
	const collapse = shell.querySelector('.collapse-toggle');
	const sync = () => collapse?.setAttribute('aria-pressed', String(shell.classList.contains('collapsed')));
	sync();
	collapse?.addEventListener('click', () => {
		const on = shell.classList.toggle('collapsed');
		try {
			localStorage.setItem(KEY, on ? '1' : '0');
		} catch {}
		sync();
	});
	const menu = shell.querySelector('.menu-toggle');
	menu?.addEventListener('click', () => {
		menu.setAttribute('aria-expanded', String(shell.classList.toggle('menu-open')));
	});
})();
