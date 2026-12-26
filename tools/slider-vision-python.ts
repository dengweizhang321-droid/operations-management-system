import path from "node:path";
import { fileURLToPath } from "node:url";

export const sliderVisionProjectRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");

/** Runtime venv is the Mac publish target; tests may point at an isolated venv. */
export function resolveSliderVisionPython() {
  return process.env.TERUISI_SLIDER_PYTHON?.trim()
    || path.join(sliderVisionProjectRoot, ".runtime", "mac-pg-runtime", "venv", "bin", "python");
}
