// Use the displayed row order, including after a table filter or sort.
export function startPlanRowSelection(
  event: MouseEvent,
  row: HTMLTableRowElement,
  anchor: string | null,
  value: boolean,
  select: (ids: string[], value: boolean) => void,
) {
  const target = event.target;
  if (event.button !== 0 || !(target instanceof Element)
    || target.closest('button, a, input:not([type="checkbox"]), select, textarea, label, [contenteditable], [role="button"], .plan-row-actions')) return;

  const rows = Array.from(row.parentElement!.querySelectorAll<HTMLTableRowElement>("tr[data-plan-id]"))
    .filter(item => item.getClientRects().length);
  let index = rows.indexOf(row);
  if (index < 0) return;
  event.preventDefault();

  function paint(next: number) {
    const range = rows.slice(Math.min(index, next), Math.max(index, next) + 1);
    select(range.map(item => item.dataset.planId!), value);
    index = next;
  }
  const from = event.shiftKey ? rows.findIndex(item => item.dataset.planId === anchor) : -1;
  if (from >= 0) {
    paint(from);
    return null;
  }

  let container = row.parentElement;
  while (container && container !== document.body) {
    if (container.scrollHeight > container.clientHeight && /auto|scroll/.test(getComputedStyle(container).overflowY)) break;
    container = container.parentElement;
  }
  const scroller = container && container !== document.body ? container : document.scrollingElement!;
  const header = row.closest("table")?.tHead?.querySelector("th");
  let y = event.clientY;
  let frame = 0;
  let dragging = !!target.closest(".plan-selection-cell");
  if (dragging) paint(index);

  function update() {
    frame = 0;
    if (!row.isConnected || !row.getClientRects().length) return stop();
    const bounds = scroller === document.scrollingElement ? null : scroller.getBoundingClientRect();
    const top = Math.max(0, bounds?.top ?? 0, header?.getBoundingClientRect().bottom ?? 0);
    const bottom = Math.min(window.innerHeight, bounds?.bottom ?? window.innerHeight);
    if (bottom <= top) return stop();
    const edge = Math.min(52, (bottom - top) / 4);
    const distance = Math.max(0, y - bottom + edge) - Math.max(0, top + edge - y);
    const canScroll = distance < 0
      ? rows[0].getBoundingClientRect().top < top
      : rows[rows.length - 1].getBoundingClientRect().bottom > bottom;
    if (distance && canScroll) {
      const previous = scroller.scrollTop;
      scroller.scrollTop += Math.sign(distance) * Math.min(20, Math.ceil(Math.abs(distance) / 3));
      if (previous !== scroller.scrollTop) frame = requestAnimationFrame(update);
    }
    // Fill skipped rows on fast moves, even when the pointer stops at the edge.
    const point = Math.max(top, Math.min(bottom - 1, y));
    let next = index;
    while (next > 0 && rows[next - 1].getBoundingClientRect().bottom > point) next--;
    while (next < rows.length - 1 && rows[next + 1].getBoundingClientRect().top <= point) next++;
    if (next !== index) paint(next);
  }
  function move(e: MouseEvent) {
    if (!(e.buttons & 1)) return stop();
    y = e.clientY;
    if (!dragging) {
      if (Math.abs(y - event.clientY) < 4) return;
      dragging = true;
      paint(index);
    }
    if (!frame) update();
  }
  function stop() {
    cancelAnimationFrame(frame);
    window.removeEventListener("mousemove", move, true);
    window.removeEventListener("mouseup", stop, true);
    window.removeEventListener("blur", stop);
  }
  window.addEventListener("mousemove", move, true);
  window.addEventListener("mouseup", stop, true);
  window.addEventListener("blur", stop);
  return stop;
}
