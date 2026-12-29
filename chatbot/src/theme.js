export const THEME_KEY = "agentflow.theme.v3";
export const APPEARANCE_KEY = "hh.shared.appearance.v1";
export const LEGACY_THEME_KEY = "agentflow.native-chat.theme";
export const THEME_PREFERENCES = ["light", "dark", "system"];

export function isThemePreference(value) {
  return THEME_PREFERENCES.includes(value);
}

export function readThemePreference(storage) {
  try {
    const current = storage.getItem(THEME_KEY);
    const legacy = storage.getItem(LEGACY_THEME_KEY);
    let preference = "light";
    if (isThemePreference(current)) preference = current;
    else if (isThemePreference(legacy)) {
      preference = legacy;
      storage.setItem(THEME_KEY, legacy);
    }
    if (legacy !== null) storage.removeItem(LEGACY_THEME_KEY);
    return preference;
  } catch {
    return "light";
  }
}

export function resolveTheme(preference, prefersDark) {
  if (preference === "system") return prefersDark ? "dark" : "light";
  return preference === "dark" ? "dark" : "light";
}

export function writeThemePreference(storage, preference) {
  if (!isThemePreference(preference)) return;
  try {
    if (storage.getItem(THEME_KEY) !== preference)
      storage.setItem(THEME_KEY, preference);
  } catch {}
}

const APPEARANCE_DEFAULTS = { font: "default", fontSize: 14, ink: "", accent: "", brandTone: "auto" };
const APPEARANCE_FONTS = ["default", "yahei", "system", "song"];
const APPEARANCE_SIZES = [13, 14, 16, 18];
const BRAND_TONES = ["auto", "light", "dark", "mono"];
const normHex = (value) =>
  typeof value === "string" && /^#[0-9a-fA-F]{6}$/.test(value.trim())
    ? value.trim().toUpperCase()
    : "";
const hexToRgba = (hex, alpha) => {
  const raw = normHex(hex);
  if (!raw) return "";
  const n = parseInt(raw.slice(1), 16);
  return `rgba(${(n >> 16) & 255}, ${(n >> 8) & 255}, ${n & 255}, ${alpha})`;
};

export function normalizeAppearance(raw) {
  const source = raw && typeof raw === "object" ? raw : {};
  return {
    font: APPEARANCE_FONTS.includes(source.font) ? source.font : APPEARANCE_DEFAULTS.font,
    fontSize: APPEARANCE_SIZES.includes(Number(source.fontSize))
      ? Number(source.fontSize)
      : APPEARANCE_DEFAULTS.fontSize,
    ink: normHex(source.ink),
    accent: normHex(source.accent),
    brandTone: BRAND_TONES.includes(source.brandTone) ? source.brandTone : APPEARANCE_DEFAULTS.brandTone,
  };
}

export function readAppearance(storage) {
  try {
    return normalizeAppearance(JSON.parse(storage.getItem(APPEARANCE_KEY) || "{}"));
  } catch {
    return { ...APPEARANCE_DEFAULTS };
  }
}

export function applyAppearance(appearance, theme) {
  const root = document.documentElement;
  const value = normalizeAppearance(appearance);
  const dark = theme === "dark";
  if (value.font === "default") root.removeAttribute("data-app-font");
  else root.dataset.appFont = value.font;
  if (value.brandTone === "auto") root.removeAttribute("data-brand-tone");
  else root.dataset.brandTone = value.brandTone;
  root.style.setProperty("--type-scale", String(value.fontSize / 14));
  for (const token of [
    "--brand", "--accent", "--brand-hover", "--link", "--hover-link", "--highlight", "--blue-soft",
    "--brand-track", "--brand-track-strong", "--hui-accent", "--hui-accent-hover",
    "--hui-accent-soft", "--hui-info", "--hui-focus-ring",
  ]) root.style.removeProperty(token);
  if (value.accent) {
    const soft = hexToRgba(value.accent, dark ? 0.2 : 0.1);
    const hover = hexToRgba(value.accent, 0.75);
    root.style.setProperty("--brand", value.accent);
    root.style.setProperty("--accent", value.accent);
    root.style.setProperty("--brand-hover", hover);
    root.style.setProperty("--link", value.accent);
    root.style.setProperty("--hover-link", hover);
    root.style.setProperty("--highlight", soft);
    root.style.setProperty("--blue-soft", soft);
    root.style.setProperty("--brand-track", hexToRgba(value.accent, dark ? 0.22 : 0.16));
    root.style.setProperty("--brand-track-strong", hexToRgba(value.accent, dark ? 0.32 : 0.26));
    root.style.setProperty("--hui-accent", value.accent);
    root.style.setProperty("--hui-accent-hover", hover);
    root.style.setProperty("--hui-accent-soft", soft);
    root.style.setProperty("--hui-info", value.accent);
    root.style.setProperty("--hui-focus-ring", value.accent);
  }
  for (const token of ["--ink", "--secondary", "--muted", "--text", "--text-strong"]) root.style.removeProperty(token);
  if (value.ink) {
    root.style.setProperty("--ink", value.ink);
    root.style.setProperty("--text", value.ink);
    root.style.setProperty("--text-strong", value.ink);
    root.style.setProperty("--secondary", hexToRgba(value.ink, 0.75));
    root.style.setProperty("--muted", hexToRgba(value.ink, 0.62));
  }
}
