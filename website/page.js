'use strict';

const nav = document.getElementById('nav');
const menu = document.getElementById('menu');
function setMenu(open) {
  menu.setAttribute('aria-expanded', String(open));
  nav.classList.toggle('open', open);
}
menu.addEventListener('click', () => setMenu(!nav.classList.contains('open')));
document.addEventListener('click', event => {
  if (!menu.contains(event.target)) setMenu(false);
});
document.addEventListener('keydown', event => {
  if (event.key !== 'Escape') return;
  if (nav.classList.contains('open')) menu.focus();
  else if (nav.contains(document.activeElement)) document.activeElement.blur();
  setMenu(false);
});

const switcher = document.querySelectorAll('.switch button');
switcher.forEach(button => button.addEventListener('click', () => {
  for (const option of switcher) {
    const active = button === option;
    option.setAttribute('aria-pressed', String(active));
    document.getElementById(option.getAttribute('aria-controls')).hidden = !active;
  }
}));

const previews = [...document.querySelectorAll('.video-teaser')];
const motion = document.getElementById('motion');
const reduced = matchMedia('(prefers-reduced-motion: reduce)');
let paused = reduced.matches;
let visible = true;
function syncPreviews() {
  motion.textContent = paused ? 'Play previews' : 'Pause previews';
  motion.setAttribute('aria-pressed', String(paused));
  for (const clip of previews) {
    if (paused || !visible || document.hidden) clip.pause();
    else clip.play().catch(() => { /* A poster remains visible when autoplay is blocked. */ });
  }
}
for (const clip of previews) {
  clip.autoplay = false;
  clip.muted = true;
}
motion.addEventListener('click', () => {
  paused = !paused;
  syncPreviews();
});
reduced.addEventListener('change', event => {
  paused = event.matches;
  syncPreviews();
});
document.addEventListener('visibilitychange', syncPreviews);
if ('IntersectionObserver' in window) {
  new IntersectionObserver(([entry]) => {
    visible = entry.isIntersecting;
    syncPreviews();
  }).observe(document.querySelector('.video-grid'));
}
syncPreviews();

const videos = document.querySelectorAll('video.video');
for (const film of videos) {
  film.addEventListener('play', () => {
    for (const other of videos) if (other !== film) other.pause();
  });
}
for (const panel of document.querySelectorAll('.recording')) {
  const video = panel.querySelector('video');
  const speeds = panel.querySelectorAll('button[data-speed]');
  for (const speed of speeds) {
    speed.addEventListener('click', () => {
      video.defaultPlaybackRate = video.playbackRate = Number(speed.dataset.speed);
      if (video.paused) video.play().catch(() => {});
    });
  }
  video.addEventListener('ratechange', () => {
    speeds.forEach(btn => btn.setAttribute('aria-pressed', String(Number(btn.dataset.speed) === video.playbackRate)));
  });
}

const evidence = document.getElementById('evidence');
const frames = document.querySelectorAll('[data-at]');
for (const frame of frames) {
  frame.addEventListener('click', () => {
    evidence.pause();
    evidence.currentTime = Number(frame.dataset.at);
    if (evidence.getBoundingClientRect().top < 55) evidence.scrollIntoView({block:'center'});
  });
}
evidence.addEventListener('timeupdate', () => {
  for (const frame of frames) {
    frame.setAttribute('aria-pressed', String(Math.abs(evidence.currentTime - Number(frame.dataset.at)) < 1/12));
  }
});
