/**
 * jsdom has no layout engine: every element reports scrollWidth /
 * clientWidth 0, so ScrollHint (App.tsx) would never overflow and its
 * "Scroll →" chip could never be exercised. These mocks drive the three
 * layout properties ScrollHint reads from a per-test mode, keyed by the
 * scroller's class (the three ScrollHint children in the app: the audit
 * table's inner scroll div, the Quickstart <pre>, the payload <pre>).
 *
 * "overflow" mirrors the manual Playwright probes (narrow viewport:
 * content wider than its box); "fits" mirrors a wide viewport where
 * everything fits and no hint may render. scrollLeft is a real
 * read/write property so tests can scroll a scroller to the end.
 */

export type LayoutMode = "overflow" | "fits";

let mode: LayoutMode = "overflow";

/** scrollWidth / clientWidth served to a ScrollHint scroller. */
const OVERFLOW_WIDTHS = { scrollWidth: 800, clientWidth: 300 };
const FITS_WIDTHS = { scrollWidth: 300, clientWidth: 300 };

export function setLayoutMode(next: LayoutMode): void {
  mode = next;
}

const scrollLeftValues = new WeakMap<object, number>();

function isScrollHintScroller(el: HTMLElement): boolean {
  return (
    el.classList.contains("scroll-hint-scroll") ||
    el.classList.contains("code-body") ||
    el.classList.contains("payload-body")
  );
}

let installed = false;

/** Install the prototype mocks once (called from setup.ts). */
export function installLayoutMocks(): void {
  if (installed) return;
  installed = true;
  const proto = HTMLElement.prototype;
  Object.defineProperty(proto, "scrollWidth", {
    configurable: true,
    get(this: HTMLElement): number {
      if (!isScrollHintScroller(this)) return 0;
      return mode === "overflow" ? OVERFLOW_WIDTHS.scrollWidth : FITS_WIDTHS.scrollWidth;
    },
  });
  Object.defineProperty(proto, "clientWidth", {
    configurable: true,
    get(this: HTMLElement): number {
      if (!isScrollHintScroller(this)) return 0;
      return mode === "overflow" ? OVERFLOW_WIDTHS.clientWidth : FITS_WIDTHS.clientWidth;
    },
  });
  Object.defineProperty(proto, "scrollLeft", {
    configurable: true,
    get(this: HTMLElement): number {
      return scrollLeftValues.get(this) ?? 0;
    },
    set(this: HTMLElement, value: number): void {
      scrollLeftValues.set(this, value);
    },
  });
}
