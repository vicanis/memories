(function () {
  'use strict';

  function byId(id) { return document.getElementById(id); }
  function element(tag, className, value) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (value !== undefined) node.textContent = value;
    return node;
  }
  function setting(name, value) {
    try {
      if (value !== undefined) window.localStorage.setItem(name, value);
      return window.localStorage.getItem(name);
    } catch (error) { return null; }
  }
  function pathFor(name) { return folder ? folder + '/' + name : name; }
  function mediaUrl(route, item) {
    return route + '?path=' + encodeURIComponent(pathFor(item.name)) + '&v=' + item.version + (route === '/thumb' ? '&preview=5' : '');
  }
  function readFolder() {
    try { return decodeURIComponent(window.location.hash.slice(1)); }
    catch (error) { return ''; }
  }

  var library = byId('library');
  var rootLabel = byId('folder-name').textContent;
  var listing = byId('listing');
  var viewer = byId('viewer');
  var stage = byId('stage');
  var playback = byId('playback');
  var fit = byId('fit');
  var volume = byId('volume');
  var sort = byId('sort');
  var views = document.querySelectorAll('[data-view]');
  var types = { folder: 'Папка', photo: 'Фото', video: 'Видео' };
  var months = ['Январь','Февраль','Март','Апрель','Май','Июнь',
    'Июль','Август','Сентябрь','Октябрь','Ноябрь','Декабрь'];
  var view = setting('archive-view') || 'grid';
  sort.value = setting('archive-sort') || 'name';
  if (!sort.value) sort.value = 'name';

  var folder = readFolder(), loaded = null, request = null, items = [], ordered = [];
  var thumbnailJobs = [], loadingThumbnail = false;
  var previousThumbs = Object.create(null), currentThumbs = Object.create(null);
  var viewerItems = [], active = -1, video = null, gesture = null, ignoreClick = 0;
  var focusAfterDismiss = null, dismissed = false;
  var viewportFullscreen = false, controlsTimer, controlsHeld = false;
  var audioContext, audioSource, audioGain;
  var savedVolume = Number(setting('archive-volume') || '100') / 100;
  if (!isFinite(savedVolume) || savedVolume < 0 || savedVolume > 1) savedVolume = 1;
  volume.value = Math.round(savedVolume * 100);
  fit.value = setting('archive-fit') || 'contain';
  if (!fit.value) fit.value = 'contain';

  function activateViewButtons() {
    for (var i = 0; i < views.length; i++) {
      views[i].setAttribute('aria-pressed', String(views[i].getAttribute('data-view') === view));
    }
  }
  function browse(path) {
    if (path === folder) return;
    window.location.hash = encodeURIComponent(path);
  }
  function folderChanged() {
    if (active !== -1) closeViewer();
    folder = readFolder();
    loaded = null;
    items = [];
    ordered = [];
    renderCrumbs();
    notice('Загрузка папки…');
    window.scrollTo(0, 0);
    refresh();
  }
  function renderCrumbs() {
    var parts = folder ? folder.split('/') : [];
    var crumbs = byId('crumbs');
    crumbs.textContent = '';
    [rootLabel].concat(parts).forEach(function (part, index) {
      var path = parts.slice(0, index).join('/');
      if (index) crumbs.appendChild(element('span', '', '/'));
      if (index === parts.length) {
        var current = element('span', '', part);
        current.setAttribute('aria-current', 'page');
        crumbs.appendChild(current);
      } else {
        var button = element('button', '', part);
        button.onclick = function () { browse(path); };
        crumbs.appendChild(button);
      }
    });
    byId('folder-name').textContent = parts.length ? parts[parts.length - 1] : rootLabel;
  }
  function refresh() {
    if (request) request.abort();
    var current = folder;
    var xhr = new XMLHttpRequest();
    request = xhr;
    xhr.open('GET', '/api/list?path=' + encodeURIComponent(current));
    xhr.timeout = 9000;
    xhr.onload = function () {
      if (request !== xhr) return;
      request = null;
      if (xhr.status !== 200) {
        if (xhr.status === 404 || loaded === null) {
          items = [];
          ordered = [];
          loaded = null;
          notice(xhr.status === 404 ? 'Папка недоступна.' : 'Не удалось загрузить папку.');
        }
        return;
      }
      if (current !== folder || loaded === xhr.responseText) return;
      try { items = JSON.parse(xhr.responseText); }
      catch (error) { return; }
      loaded = xhr.responseText;
      if (active === -1) render();
    };
    xhr.onerror = xhr.ontimeout = function () {
      if (request !== xhr) return;
      request = null;
      if (loaded === null) notice('Не удалось связаться с архивом.');
    };
    xhr.send();
  }

  function notice(value) {
    byId('count').textContent = '';
    listing.textContent = '';
    listing.appendChild(element('p', 'empty', value));
    thumbnailJobs = [];
    currentThumbs = Object.create(null);
  }
  function compareName(a, b) {
    return a.name.localeCompare(b.name, 'ru', { numeric: true, sensitivity: 'base' }) ||
      (a.name > b.name ? 1 : a.name < b.name ? -1 : 0);
  }
  function compare(a, b) {
    if (a.kind === 'folder' || b.kind === 'folder') {
      if (a.kind !== b.kind) return a.kind === 'folder' ? -1 : 1;
      return compareName(a, b);
    }
    if (sort.value === 'kind' && a.kind !== b.kind) return a.kind === 'photo' ? -1 : 1;
    if (sort.value === 'date') {
      var left = a.date ? a.date.slice(0, 7) : a.date === null ? '1' : '';
      var right = b.date ? b.date.slice(0, 7) : b.date === null ? '1' : '';
      if (left !== right) return left > right ? -1 : 1;
    }
    return compareName(a, b);
  }
  function groupName(item) {
    if (item.kind === 'folder') return 'Папки';
    if (sort.value === 'kind') return item.kind === 'photo' ? 'Фото' : 'Видео';
    if (sort.value === 'date') {
      if (item.date === null) return 'Определяем дату съёмки';
      if (!item.date) return 'Без даты съёмки';
      return months[Number(item.date.slice(5, 7)) - 1] + ' ' + item.date.slice(0, 4);
    }
    return '';
  }
  function displayDate(item) {
    return item.date ? item.date.split('-').reverse().join('.') : '—';
  }
  function displaySize(size) {
    if (size === undefined) return '—';
    if (size < 1024) return size + ' Б';
    var units = ['КБ', 'МБ', 'ГБ', 'ТБ'];
    var unit = 0;
    size /= 1024;
    while (size >= 1024 && unit < units.length - 1) { unit++; size /= 1024; }
    return (size >= 10 ? size.toFixed(0) : size.toFixed(1)).replace('.', ',') + ' ' + units[unit];
  }
  function card(item) {
    var button = element('button', 'card');
    button.setAttribute('data-entry', item.name);
    button.title = item.name;
    var thumb = element('span', 'thumb');
    thumb.setAttribute('aria-hidden', 'true');
    if (item.kind === 'folder') {
      thumb.appendChild(element('i', 'icon icon-folder'));
      button.onclick = function () { browse(pathFor(item.name)); };
    } else {
      var url = mediaUrl('/thumb', item);
      var job = previousThumbs[url];
      if (!job) {
        var image = element('img');
        image.alt = '';
        image.hidden = true;
        job = { node: image, url: url, attempts: 0, serial: 0, after: 0, state: 'queued' };
      } else if (item.preview_ready && !job.ready && job.state !== 'done') {
        job.attempts = 0;
        job.after = 0;
        if (job.state === 'failed') job.state = 'queued';
      }
      job.ready = item.preview_ready;
      currentThumbs[url] = job;
      if (job.state === 'queued') thumbnailJobs.push(job);
      thumb.appendChild(job.node);
      thumb.appendChild(element('span', 'badge', item.kind === 'video' ? '▶' : 'Фото'));
      button.onclick = function () { openViewer(item, button); };
    }
    button.appendChild(thumb);
    var caption = element('span', 'caption');
    caption.appendChild(element('span', 'filename', item.name));
    if (view !== 'table') {
      var details = types[item.kind];
      if (item.date) details += ' · ' + displayDate(item);
      if (view === 'list' && item.size !== undefined) details += ' · ' + displaySize(item.size);
      caption.appendChild(element('span', 'detail', details));
    }
    button.appendChild(caption);
    return button;
  }
  function table(parent) {
    var wrapper = element('div', 'table-wrap');
    var tableNode = element('table', 'table');
    var head = tableNode.createTHead().insertRow();
    ['Имя', 'Тип', 'Дата съёмки', 'Размер'].forEach(function (label) {
      var cell = element('th', '', label);
      cell.scope = 'col';
      head.appendChild(cell);
    });
    var body = element('tbody');
    tableNode.appendChild(body);
    wrapper.appendChild(tableNode);
    parent.appendChild(wrapper);
    return body;
  }
  function render() {
    var focused = document.activeElement && document.activeElement.getAttribute('data-entry');
    var replacement = null;
    thumbnailJobs = [];
    previousThumbs = currentThumbs;
    currentThumbs = Object.create(null);
    if (!items.length) {
      notice('В этой папке пока нет фото и видео.');
      return;
    }
    ordered = items.slice().sort(compare);
    var count = { folder: 0, photo: 0, video: 0 };
    ordered.forEach(function (item) { count[item.kind]++; });
    byId('count').textContent = count.folder + ' папок · ' + count.photo + ' фото · ' + count.video + ' видео';
    var result = document.createDocumentFragment();
    var group = null, container;
    ordered.forEach(function (item) {
      var name = groupName(item);
      if (name !== group) {
        group = name;
        var section = element('section', 'group');
        if (group) section.appendChild(element('h3', '', group));
        if (view === 'table') {
          container = table(section);
        } else {
          container = element('div', view);
          section.appendChild(container);
        }
        result.appendChild(section);
      }
      var entry = card(item);
      if (item.name === focused) replacement = entry;
      if (view === 'table') {
        var row = container.insertRow();
        row.insertCell().appendChild(entry);
        [types[item.kind], displayDate(item), displaySize(item.size)].forEach(function (value) {
          row.insertCell().textContent = value;
        });
      } else {
        container.appendChild(entry);
      }
    });
    listing.textContent = '';
    listing.appendChild(result);
    if (replacement) replacement.focus();
    loadThumbnail();
  }
  function loadThumbnail() {
    if (loadingThumbnail || active !== -1 || document.hidden) return;
    var now = Date.now();
    for (var i = 0; i < thumbnailJobs.length; i++) {
      var job = thumbnailJobs[i];
      var rect = job.node.parentNode.getBoundingClientRect();
      if (rect.bottom >= -200 && rect.top <= window.innerHeight + 300 && job.after <= now) {
        thumbnailJobs.splice(i, 1);
        startThumbnail(job);
        return;
      }
    }
  }
  function startThumbnail(job) {
    loadingThumbnail = true;
    job.state = 'loading';
    job.node.onload = function () {
      job.node.hidden = false;
      job.state = 'done';
      loadingThumbnail = false;
      loadThumbnail();
    };
    job.node.onerror = function () {
      job.attempts++;
      job.state = 'failed';
      if (job.attempts < 3 && currentThumbs[job.url] === job) {
        job.state = 'queued';
        job.after = Date.now() + 2000 * job.attempts;
        thumbnailJobs.push(job);
      }
      loadingThumbnail = false;
      window.setTimeout(loadThumbnail, 150);
    };
    job.node.src = job.url + (job.serial ? '&retry=' + job.serial : '');
    job.serial++;
  }

  function setPosition() {
    byId('position').textContent = (active + 1) + ' / ' + viewerItems.length;
    byId('previous').disabled = active === 0;
    byId('next').disabled = active === viewerItems.length - 1;
  }
  function openViewer(item, source) {
    if (active !== -1) return;
    focusAfterDismiss = source;
    viewerItems = ordered.filter(function (entry) { return entry.kind !== 'folder'; });
    active = viewerItems.indexOf(item);
    if (active < 0) return;
    dismissed = false;
    viewer.hidden = false;
    library.setAttribute('aria-hidden', 'true');
    library.inert = true;
    document.body.classList.add('viewing');
    byId('close').focus();
    present();
  }
  function stopVideo() {
    if (video) {
      var player = video;
      video = null;
      player.pause();
      if (audioSource) {
        audioSource.disconnect();
        audioGain.disconnect();
        audioSource = audioGain = null;
      }
      player.removeAttribute('src');
      player.load();
    }
  }
  function closeViewer() {
    if (active === -1) return;
    dismissed = true;
    if (nativeFullscreen()) leaveFullscreen();
    viewportFullscreen = false;
    active = -1;
    stopVideo();
    viewer.hidden = true;
    syncVideoFullscreen();
    stage.textContent = '';
    library.removeAttribute('aria-hidden');
    library.inert = false;
    document.body.classList.remove('viewing');
    if (focusAfterDismiss) focusAfterDismiss.focus();
    if (loaded !== null) render();
  }
  function move(step) {
    if (active + step < 0 || active + step >= viewerItems.length) return;
    active += step;
    present();
    if (document.activeElement.disabled) (videoFullscreen() ? viewer : byId('close')).focus();
  }
  function message(value) {
    var previous = stage.querySelector('p');
    if (previous) stage.removeChild(previous);
    stage.appendChild(element('p', '', value));
  }
  function present() {
    stopVideo();
    stage.textContent = '';
    var item = viewerItems[active];
    byId('media-title').textContent = item.name;
    setPosition();
    playback.hidden = item.kind !== 'video';
    byId('photo-fullscreen').hidden = item.kind === 'video';
    if (item.kind === 'photo') {
      syncVideoFullscreen();
      var image = element('img');
      image.alt = item.name;
      var tries = 0;
      var url = mediaUrl(item.convert ? '/photo' : '/media', item);
      image.onerror = function () {
        if (image.parentNode !== stage) return;
        if (!item.convert && tries === 0) url = mediaUrl('/thumb', item);
        if (++tries <= 3) {
          window.setTimeout(function () { if (image.parentNode === stage) image.src = url + '&retry=' + tries; }, 1200);
        } else message('Не удалось открыть фото.');
      };
      stage.appendChild(image);
      image.src = url;
      return;
    }
    var player = element('video');
    video = player;
    player.setAttribute('data-fit', fit.value);
    player.setAttribute('playsinline', '');
    player.setAttribute('webkit-playsinline', '');
    player.preload = 'metadata';
    player.addEventListener('error', function () {
      if (video === player) message('Этот браузер не смог воспроизвести видео.');
    });
    ['play', 'pause', 'timeupdate', 'durationchange', 'volumechange', 'ended'].forEach(function (event) {
      player.addEventListener(event, function () { if (video === player) updatePlayer(); });
    });
    player.poster = mediaUrl('/thumb', item);
    player.src = mediaUrl('/media', item);
    stage.appendChild(player);
    syncVideoFullscreen();
    updatePlayer();
    play();
  }
  function stamp(time) {
    time = isFinite(time) ? Math.floor(time) : 0;
    var minutes = Math.floor(time / 60);
    var seconds = time % 60;
    return minutes + ':' + (seconds < 10 ? '0' : '') + seconds;
  }
  function updatePlayer() {
    var playing = !video.paused && !video.ended;
    byId('play').textContent = playing ? 'Ⅱ' : '▶';
    byId('play').setAttribute('aria-label', playing ? 'Пауза' : 'Воспроизвести');
    byId('seek').value = video.duration ? Math.round(video.currentTime / video.duration * 1000) : 0;
    byId('seek').disabled = !isFinite(video.duration);
    byId('elapsed').textContent = stamp(video.currentTime);
    byId('duration').textContent = stamp(video.duration);
    var mute = byId('mute');
    var muted = video.muted || savedVolume === 0;
    var label = muted ? 'Включить звук' : 'Выключить звук';
    mute.setAttribute('aria-label', label);
    mute.setAttribute('aria-pressed', String(muted));
    mute.title = label;
  }
  function applyVolume() {
    var nativeVolume = false;
    try {
      video.volume = savedVolume;
      nativeVolume = Math.abs(video.volume - savedVolume) < 0.001;
    } catch (error) {}
    var AudioContextClass = window.AudioContext || window.webkitAudioContext;
    if (!nativeVolume && !audioGain && AudioContextClass) {
      try {
        audioContext = audioContext || new AudioContextClass();
        audioGain = audioContext.createGain();
        audioGain.connect(audioContext.destination);
        audioSource = audioContext.createMediaElementSource(video);
        audioSource.connect(audioGain);
      } catch (error) {
        if (audioGain) audioGain.disconnect();
        audioSource = audioGain = null;
      }
    }
    if (audioGain) {
      audioGain.gain.value = video.muted ? 0 : savedVolume;
      if (audioContext.state === 'suspended' && audioContext.resume) {
        var resumed = audioContext.resume();
        if (resumed && resumed.catch) resumed.catch(function () {});
      }
    }
    volume.title = nativeVolume || audioGain ? 'Громкость' : 'Громкость регулируется на устройстве';
    return nativeVolume || audioGain;
  }
  function play() {
    if (!video) return;
    if (!video.paused && !video.ended) { video.pause(); return; }
    applyVolume();
    var result = video.play();
    if (result && result.catch) result.catch(function () {});
  }
  function nativeFullscreen() {
    return (document.fullscreenElement || document.webkitFullscreenElement ||
      document.webkitCurrentFullScreenElement) === viewer;
  }
  function videoFullscreen() {
    return Boolean(video && (viewportFullscreen || nativeFullscreen()));
  }
  function hideControls() {
    window.clearTimeout(controlsTimer);
    if (videoFullscreen() && playback.contains(document.activeElement)) viewer.focus();
    viewer.classList.remove('controls-visible');
  }
  function showControls() {
    if (!videoFullscreen()) return;
    viewer.classList.add('controls-visible');
    window.clearTimeout(controlsTimer);
    controlsTimer = window.setTimeout(function () {
      if (controlsHeld) showControls();
      else hideControls();
    }, 3000);
  }
  function toggleControls() {
    if (viewer.classList.contains('controls-visible')) hideControls();
    else showControls();
  }
  function syncVideoFullscreen() {
    var enabled = videoFullscreen();
    if (enabled !== viewer.classList.contains('video-fullscreen')) {
      viewer.classList.toggle('video-fullscreen', enabled);
      controlsHeld = false;
      hideControls();
      if (enabled) viewer.focus();
      else if (video && !viewer.hidden) byId('fullscreen').focus();
    }
    var label = enabled ? 'Выйти из полного экрана' : 'Полный экран';
    var button = byId('fullscreen');
    button.setAttribute('aria-label', label);
    button.title = label;
  }
  function leaveFullscreen() {
    var exit = document.exitFullscreen || document.webkitExitFullscreen || document.webkitCancelFullScreen;
    viewportFullscreen = false;
    if (nativeFullscreen() && exit) {
      exit.call(document);
    } else {
      syncVideoFullscreen();
    }
  }
  function fullscreenChanged() {
    viewportFullscreen = false;
    if (active === -1 && nativeFullscreen()) leaveFullscreen();
    else syncVideoFullscreen();
  }
  function fullscreen() {
    if (viewportFullscreen || nativeFullscreen()) { leaveFullscreen(); return; }
    viewportFullscreen = Boolean(video);
    syncVideoFullscreen();
    var enter = viewer.requestFullscreen || viewer.webkitRequestFullscreen || viewer.webkitRequestFullScreen;
    if (enter) {
      try {
        var result = enter.call(viewer);
        if (result && result.catch) result.catch(function () {});
      } catch (error) {}
    }
  }

  function arrowFocus(event, key, root) {
    var buttons = root.querySelectorAll('button, select, input');
    var from = document.activeElement;
    if (!root.contains(from)) {
      event.preventDefault();
      var first = root.querySelector(root === library ? '.card' : '#close');
      if (first) first.focus();
      return;
    }
    var box = from.getBoundingClientRect();
    var x = (box.left + box.right) / 2, y = (box.top + box.bottom) / 2;
    var best = null, score = Infinity;
    for (var i = 0; i < buttons.length; i++) {
      var button = buttons[i];
      if (button === from || button.disabled || !button.getClientRects().length) continue;
      var rect = button.getBoundingClientRect();
      var dx = (rect.left + rect.right) / 2 - x, dy = (rect.top + rect.bottom) / 2 - y;
      var across = key === 'ArrowLeft' || key === 'ArrowRight';
      var forward = across ? dx : dy;
      var cross = across ? dy : dx;
      if ((key === 'ArrowLeft' || key === 'ArrowUp' ? -forward : forward) < 5) continue;
      var distance = Math.abs(forward) + 3 * Math.abs(cross);
      if (distance < score) { best = button; score = distance; }
    }
    if (best) best.focus();
    event.preventDefault();
  }

  document.addEventListener('keydown', function (event) {
    var codes = { 27: 'Escape', 37: 'ArrowLeft', 38: 'ArrowUp', 39: 'ArrowRight',
      40: 'ArrowDown', 461: 'Back', 10009: 'Back', 413: 'MediaStop', 415: 'MediaPlay',
      19: 'MediaPause', 179: 'MediaPlayPause' };
    var key = codes[event.keyCode] || event.key;
    var back = key === 'Escape' || key === 'Back' || key === 'BrowserBack' || key === 'Backspace';
    var target = event.target;
    if (active !== -1) {
      if (back && (viewportFullscreen || nativeFullscreen())) {
        event.preventDefault();
        leaveFullscreen();
      } else if (back || key === 'MediaStop') {
        event.preventDefault();
        closeViewer();
      } else if (key === 'MediaPlayPause' || key === 'MediaPlay' || key === 'MediaPause') {
        event.preventDefault();
        if (key === 'MediaPause' && video) video.pause();
        else if (key !== 'MediaPlay' || !video || video.paused) play();
        showControls();
      } else if (videoFullscreen() && !viewer.classList.contains('controls-visible') &&
                 (key === 'Enter' || key === 'Tab' || key === 'ArrowDown' || key === 'ArrowUp' || key === ' ')) {
        event.preventDefault();
        showControls();
        byId(key === 'Tab' && event.shiftKey ? 'fullscreen' : 'play').focus();
      } else if ((key === 'ArrowLeft' || key === 'ArrowRight') &&
                 target.tagName !== 'INPUT' && target.tagName !== 'SELECT') {
        if (playback.contains(target)) {
          arrowFocus(event, key, playback);
        } else {
          event.preventDefault();
          move(key === 'ArrowLeft' ? -1 : 1);
        }
      } else if ((key === 'ArrowDown' || key === 'ArrowUp') && target.tagName !== 'SELECT') {
        arrowFocus(event, key, viewer);
      } else if (key === 'Tab') {
        var nodes = viewer.querySelectorAll('button:not(:disabled), input:not(:disabled)');
        var enabled = Array.prototype.filter.call(nodes, function (node) { return node.getClientRects().length; });
        if (event.shiftKey && target === enabled[0]) {
          event.preventDefault();
          enabled[enabled.length - 1].focus();
        } else if (!event.shiftKey && target === enabled[enabled.length - 1]) {
          event.preventDefault();
          enabled[0].focus();
        }
      }
      if (playback.contains(target)) showControls();
    } else if (back && folder) {
      event.preventDefault();
      browse(folder.split('/').slice(0, -1).join('/'));
    } else if (key && key.indexOf('Arrow') === 0 && target.tagName !== 'SELECT') {
      arrowFocus(event, key, library);
    }
  });

  stage.addEventListener('touchstart', function (event) {
    var touch = event.touches[0];
    gesture = event.touches.length === 1 ? { x: touch.clientX, y: touch.clientY } : null;
  });
  stage.addEventListener('touchcancel', function () { gesture = null; });
  stage.addEventListener('touchend', function (event) {
    if (!gesture || dismissed) return;
    var touch = event.changedTouches[0];
    var dx = touch.clientX - gesture.x, dy = touch.clientY - gesture.y;
    gesture = null;
    if (Math.max(Math.abs(dx), Math.abs(dy)) < 50) {
      if (videoFullscreen()) {
        ignoreClick = Date.now() + 450;
        if (event.cancelable) event.preventDefault();
        toggleControls();
      }
      return;
    }
    ignoreClick = Date.now() + 450;
    if (event.cancelable) event.preventDefault();
    if (Math.abs(dx) > Math.abs(dy)) move(dx < 0 ? 1 : -1);
    else closeViewer();
  }, false);
  stage.onclick = function () {
    if (Date.now() <= ignoreClick) return;
    if (videoFullscreen()) toggleControls();
    else play();
  };
  viewer.addEventListener('mousemove', showControls);
  playback.addEventListener('focusin', showControls);
  function holdControls() {
    if (!videoFullscreen()) return;
    controlsHeld = true;
    showControls();
  }
  function releaseControls() {
    if (!controlsHeld) return;
    controlsHeld = false;
    showControls();
  }
  playback.addEventListener('mousedown', holdControls);
  playback.addEventListener('touchstart', holdControls);
  ['mouseup', 'touchend', 'touchcancel'].forEach(function (event) {
    document.addEventListener(event, releaseControls);
  });
  document.addEventListener('fullscreenchange', fullscreenChanged);
  document.addEventListener('webkitfullscreenchange', fullscreenChanged);

  byId('previous').onclick = function () { move(-1); };
  byId('next').onclick = function () { move(1); };
  byId('close').onclick = closeViewer;
  byId('fullscreen').onclick = fullscreen;
  byId('photo-fullscreen').onclick = fullscreen;
  byId('play').onclick = play;
  byId('mute').onclick = function () {
    if (!video) return;
    if (savedVolume === 0) {
      volume.value = 50;
      volume.oninput();
    } else {
      video.muted = !video.muted;
      applyVolume();
      updatePlayer();
    }
  };
  volume.oninput = volume.onchange = function () {
    if (!video) return;
    var previous = savedVolume;
    savedVolume = Number(volume.value) / 100;
    if (savedVolume > 0) video.muted = false;
    if (applyVolume()) {
      setting('archive-volume', volume.value);
    } else {
      savedVolume = previous;
      volume.value = Math.round(previous * 100);
    }
    updatePlayer();
    showControls();
  };
  fit.onchange = function () {
    if (video) video.setAttribute('data-fit', fit.value);
    setting('archive-fit', fit.value);
    showControls();
  };
  byId('seek').oninput = byId('seek').onchange = function () {
    if (video && isFinite(video.duration)) video.currentTime = Number(this.value) * video.duration / 1000;
  };
  sort.onchange = function () { setting('archive-sort', sort.value); if (loaded !== null) render(); };
  for (var i = 0; i < views.length; i++) {
    views[i].onclick = function () {
      view = this.getAttribute('data-view');
      setting('archive-view', view);
      activateViewButtons();
      if (loaded !== null) render();
    };
  }
  window.addEventListener('hashchange', folderChanged);
  window.addEventListener('scroll', loadThumbnail);
  window.addEventListener('resize', loadThumbnail);
  document.addEventListener('visibilitychange', function () { if (!document.hidden) { refresh(); loadThumbnail(); } });
  window.setInterval(function () { if (!document.hidden && !request) refresh(); }, 6000);
  window.setInterval(loadThumbnail, 750);
  activateViewButtons();
  folderChanged();
}());
