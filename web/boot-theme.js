// Loaded synchronously from <head> (CSP forbids inline scripts) so the first paint already has the right theme and appearance.
// Read-only mirror of readThemePreference/readAppearance/applyTheme in app.js; app.js still migrates and clears the legacy key.
(function(){
  var root=document.documentElement,theme='light';
  try{
    var valid=function(value){return value==='light'||value==='dark'||value==='system'};
    var preference=localStorage.getItem('agentflow.theme.v3');
    if(!valid(preference))preference=localStorage.getItem('agentflow.native-chat.theme');
    if(!valid(preference))preference=localStorage.getItem('hhcortex.theme.v3');
    if(!valid(preference))preference='light';
    theme=preference==='system'?(matchMedia('(prefers-color-scheme: dark)').matches?'dark':'light'):preference;
    document.documentElement.dataset.theme=theme;
    var raw=localStorage.getItem('hh.shared.appearance.v1'),appearance={};
    try{appearance=JSON.parse(raw||'{}')||{}}catch(e){appearance={}}
    if(!appearance||typeof appearance!=='object')appearance={};
    var fonts=['default','yahei','system','song'],sizes=[13,14,16,18],tones=['auto','light','dark','mono'];
    var font=fonts.indexOf(appearance.font)>=0?appearance.font:'default';
    var size=sizes.indexOf(Number(appearance.fontSize))>=0?Number(appearance.fontSize):14;
    var tone=tones.indexOf(appearance.brandTone)>=0?appearance.brandTone:'auto';
    var hex=function(value){return typeof value==='string'&&/^#[0-9a-fA-F]{6}$/.test(value.trim())?value.trim().toUpperCase():''};
    var rgba=function(value,alpha){var h=hex(value);if(!h)return'';var n=parseInt(h.slice(1),16);return'rgba('+((n>>16)&255)+', '+((n>>8)&255)+', '+(n&255)+', '+alpha+')'};
    var ink=hex(appearance.ink),accent=hex(appearance.accent),dark=theme==='dark';
    if(font==='default')root.removeAttribute('data-app-font');else root.dataset.appFont=font;
    if(tone==='auto')root.removeAttribute('data-brand-tone');else root.dataset.brandTone=tone;
    root.style.setProperty('--type-scale',String(size/14));
    if(accent){var soft=rgba(accent,dark?.20:.10),hover=rgba(accent,.75);root.style.setProperty('--brand',accent);root.style.setProperty('--accent',accent);root.style.setProperty('--brand-hover',hover);root.style.setProperty('--link',accent);root.style.setProperty('--hover-link',hover);root.style.setProperty('--highlight',soft);root.style.setProperty('--blue-soft',soft);root.style.setProperty('--brand-track',rgba(accent,dark?.22:.16));root.style.setProperty('--brand-track-strong',rgba(accent,dark?.32:.26));root.style.setProperty('--hui-accent',accent);root.style.setProperty('--hui-accent-hover',hover);root.style.setProperty('--hui-accent-soft',soft);root.style.setProperty('--hui-info',accent);root.style.setProperty('--hui-focus-ring',accent)}
    if(ink){root.style.setProperty('--ink',ink);root.style.setProperty('--text',ink);root.style.setProperty('--text-strong',ink);root.style.setProperty('--secondary',rgba(ink,.75));root.style.setProperty('--muted',rgba(ink,.62))}
  }catch(e){if(!root.dataset.theme)root.dataset.theme=theme||'light'}
})();
