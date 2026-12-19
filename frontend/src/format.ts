/** Presentation only. Always compare unrounded values and keep missing evidence distinct from zero. */
export function fixed(value?: number | null, suffix = "", digits = 2) {
  if (value == null || !Number.isFinite(value)) return "待核";
  const text = value.toFixed(digits);
  return (Number(text) === 0 ? (0).toFixed(digits) : text) + suffix;
}
