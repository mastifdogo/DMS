// Light or dark, the visitor's choice, remembered in this browser. Load it in
// <head> WITHOUT defer or async, so the choice applies before the page is
// drawn (no white flash on a dark page):
//   <script src="/theme.js"></script>
// Choices: "system" (the default: follows the device), "light", "dark".
// Sets data-theme on <html> ("light" or "dark"; none for "system"), which
// app.css reads. Two ways to offer it, use either or both:
//   - a button with class "theme-toggle" (the sidebar's foot): each click
//     goes System → Light → Dark; its label, title and icon show the choice;
//   - radio buttons named "theme" with values system, light, dark (a
//     Settings page; app.css's "segmented" class suits them).
(() => {
	const KEY = 'docwiki.theme';
	const ORDER = ['system', 'light', 'dark'];
	const NAMES = { system: 'System', light: 'Light', dark: 'Dark' };
	const ICONS = {
		system: '<circle cx="12" cy="12" r="8" /><path d="M12 4a8 8 0 0 1 0 16z" fill="currentColor" />',
		light: '<circle cx="12" cy="12" r="4" /><path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4" />',
		dark: '<path d="M20 14.5A8 8 0 1 1 9.5 4a6.5 6.5 0 0 0 10.5 10.5z" />'
	};
	const read = () => {
		try {
			const v = localStorage.getItem(KEY);
			return ORDER.includes(v) ? v : 'system';
		} catch {
			return 'system';
		}
	};
	const apply = (choice) => {
		if (choice === 'system') document.documentElement.removeAttribute('data-theme');
		else document.documentElement.setAttribute('data-theme', choice);
	};
	apply(read());

	const show = (choice) => {
		for (const b of document.querySelectorAll('.theme-toggle')) {
			const words = `Theme: ${NAMES[choice]}`;
			b.title = `${words}. Click for ${NAMES[ORDER[(ORDER.indexOf(choice) + 1) % 3]]}`;
			b.setAttribute('aria-label', words);
			const label = b.querySelector('.label');
			if (label) label.textContent = words;
			const svg = b.querySelector('svg');
			if (svg) svg.innerHTML = ICONS[choice];
		}
		for (const r of document.querySelectorAll('input[type="radio"][name="theme"]')) {
			r.checked = r.value === choice;
			r.closest('label')?.classList.toggle('on', r.checked);
		}
	};
	const choose = (choice) => {
		try {
			if (choice === 'system') localStorage.removeItem(KEY);
			else localStorage.setItem(KEY, choice);
		} catch {}
		apply(choice);
		show(choice);
	};
	const wire = () => {
		for (const b of document.querySelectorAll('.theme-toggle'))
			b.addEventListener('click', () => choose(ORDER[(ORDER.indexOf(read()) + 1) % 3]));
		for (const r of document.querySelectorAll('input[type="radio"][name="theme"]'))
			r.addEventListener('change', () => r.checked && choose(r.value));
		show(read());
	};
	if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', wire);
	else wire();
	// Another tab changed it.
	addEventListener('storage', (e) => {
		if (e.key === KEY) {
			apply(read());
			show(read());
		}
	});
})();
