/* Supernote viewer — front end.  Every page is rendered server-side
   (snview.py) and arrives as a PNG; this file only handles navigation. */
(function () {
	'use strict';

	var state = { docs: [], doc: 0, page: 0, ink: true, hl: true, zoom: 'fit' };

	var el = {
		name: document.getElementById('doc-name'),
		kind: document.getElementById('doc-kind'),
		rail: document.getElementById('rail'),
		stage: document.getElementById('stage'),
		img: document.getElementById('page'),
		spinner: document.getElementById('spinner'),
		error: document.getElementById('error'),
		counter: document.getElementById('counter'),
		prev: document.getElementById('prev'),
		next: document.getElementById('next'),
		ink: document.getElementById('toggle-ink'),
		hl: document.getElementById('toggle-hl'),
		zoom: document.getElementById('zoom'),
		download: document.getElementById('download')
	};

	function current() { return state.docs[state.doc]; }

	function pageUrl(page, opts) {
		opts = opts || {};
		var q = [];
		if (!opts.thumb) {
			q.push('ink=' + (state.ink ? 1 : 0), 'hl=' + (state.hl ? 1 : 0));
		}
		if (opts.thumb) q.push('w=180');
		if (opts.download) q.push('download=1');
		return '/api/page/' + state.doc + '/' + page + (q.length ? '?' + q.join('&') : '');
	}

	function applyZoom() {
		var img = el.img;
		img.style.width = '';
		img.style.maxWidth = '';
		img.style.maxHeight = '';
		if (state.zoom === 'fit') { img.style.maxWidth = '100%'; }
		else if (state.zoom === 'page') {
			img.style.maxHeight = 'calc(100vh - 128px)';
			img.style.width = 'auto';
			img.style.maxWidth = '100%';
		} else {
			var scale = parseFloat(state.zoom);
			img.style.maxHeight = 'none';
			img.style.maxWidth = 'none';
			img.style.width = Math.round(img.naturalWidth * scale) + 'px';
		}
	}

	function show(page) {
		var doc = current();
		if (!doc) return;
		state.page = Math.max(0, Math.min(doc.pages - 1, page));
		el.error.hidden = true;
		el.spinner.hidden = false;
		el.img.style.visibility = 'hidden';

		el.img.onload = function () {
			el.img.style.visibility = 'visible';
			el.spinner.hidden = true;
			applyZoom();
		};
		el.img.onerror = function () {
			el.spinner.hidden = true;
			el.error.hidden = false;
			el.error.textContent = 'Could not render page ' + (state.page + 1) + '.';
		};
		el.img.src = pageUrl(state.page);

		el.counter.textContent = (state.page + 1) + ' / ' + doc.pages;
		el.prev.disabled = state.page === 0;
		el.next.disabled = state.page >= doc.pages - 1;
		el.download.href = pageUrl(state.page, { download: true });
		el.download.setAttribute('download', doc.name + '-page' + (state.page + 1) + '.png');
		markActiveThumb();
		window.location.hash = '#' + state.doc + '/' + state.page;
	}

	function buildRail() {
		el.rail.innerHTML = '';
		if (state.docs.length > 1) {
			state.docs.forEach(function (doc, i) {
				var row = document.createElement('div');
				row.className = 'doc' + (i === state.doc ? ' active' : '');
				row.textContent = doc.name;
				row.title = doc.name;
				row.onclick = function () { selectDoc(i); };
				el.rail.appendChild(row);
			});
		}
		var doc = current();
		for (var p = 0; p < doc.pages; p++) {
			var wrap = document.createElement('div');
			wrap.className = 'thumb';
			wrap.dataset.page = String(p);
			var img = document.createElement('img');
			img.loading = 'lazy';
			img.src = pageUrl(p, { thumb: true });
			img.alt = 'page ' + (p + 1);
			wrap.appendChild(img);
			var num = document.createElement('span');
			num.className = 'num';
			num.textContent = String(p + 1);
			wrap.appendChild(num);
			wrap.onclick = function (idx) { return function () { show(idx); }; }(p);
			el.rail.appendChild(wrap);
		}
		markActiveThumb();
	}

	function markActiveThumb() {
		var thumbs = el.rail.querySelectorAll('.thumb');
		for (var i = 0; i < thumbs.length; i++) {
			thumbs[i].classList.toggle('active', Number(thumbs[i].dataset.page) === state.page);
		}
		var active = el.rail.querySelector('.thumb.active');
		if (active && active.scrollIntoView) {
			active.scrollIntoView({ block: 'nearest' });
		}
	}

	function selectDoc(i) {
		state.doc = i;
		state.page = 0;
		buildRail();
		describe();
		show(0);
	}

	function describe() {
		var doc = current();
		el.name.textContent = doc.name;
		el.name.title = doc.name + (doc.pdf ? '  (annotating ' + doc.pdf + ')' : '');
		var kinds = {
			notebook: 'notebook',
			'annotated-pdf': 'PDF + markup',
			marks: 'ink only',
			pdf: 'PDF'
		};
		var bits = [kinds[doc.kind] || doc.kind, doc.pages + ' pages'];
		if (doc.highlights) bits.push(doc.highlights + ' highlights');
		if (doc.width) bits.push(doc.width + '×' + doc.height);
		el.kind.textContent = bits.join(' · ');
		document.title = doc.name + ' — Supernote viewer';
	}

	function toggle(source, key, pageReload) {
		state[key] = source.checked;
		if (pageReload) show(state.page);
		else buildRail();
	}

	el.ink.addEventListener('change', function () { toggle(el.ink, 'ink', true); });
	el.hl.addEventListener('change', function () { toggle(el.hl, 'hl', true); });
	el.zoom.addEventListener('change', function () {
		state.zoom = el.zoom.value;
		applyZoom();
	});
	el.prev.addEventListener('click', function () { show(state.page - 1); });
	el.next.addEventListener('click', function () { show(state.page + 1); });
	el.img.addEventListener('load', applyZoom);
	window.addEventListener('resize', applyZoom);

	document.addEventListener('keydown', function (e) {
		if (e.target.tagName === 'SELECT' || e.target.tagName === 'INPUT') return;
		if (e.key === 'ArrowRight' || e.key === 'PageDown' || e.key === ' ') {
			e.preventDefault();
			show(state.page + 1);
		} else if (e.key === 'ArrowLeft' || e.key === 'PageUp') {
			e.preventDefault();
			show(state.page - 1);
		} else if (e.key === 'Home') {
			show(0);
		} else if (e.key === 'End') {
			show(current().pages - 1);
		} else if (e.key === 'i') {
			el.ink.checked = !el.ink.checked;
			toggle(el.ink, 'ink', true);
		} else if (e.key === 'l') {
			el.hl.checked = !el.hl.checked;
			toggle(el.hl, 'hl', true);
		} else if (e.key === 'f') {
			el.zoom.value = 'fit';
			state.zoom = 'fit';
			applyZoom();
		} else if (e.key === '+' || e.key === '=') {
			el.zoom.value = '2';
			state.zoom = '2';
			applyZoom();
		} else if (e.key === '-') {
			el.zoom.value = '1';
			state.zoom = '1';
			applyZoom();
		}
	});

	fetch('/api/docs').then(function (r) { return r.json(); }).then(function (data) {
		state.docs = data.docs;
		if (!state.docs.length) {
			el.error.hidden = false;
			el.error.textContent = 'No documents.';
			return;
		}
		var hash = window.location.hash.replace('#', '').split('/');
		var docIdx = parseInt(hash[0], 10);
		var pageIdx = parseInt(hash[1], 10);
		state.doc = (docIdx >= 0 && docIdx < state.docs.length) ? docIdx : 0;
		buildRail();
		describe();
		show(isNaN(pageIdx) ? 0 : pageIdx);
	}).catch(function (e) {
		el.error.hidden = false;
		el.error.textContent = 'Could not reach the viewer server: ' + e.message;
	});
})();
