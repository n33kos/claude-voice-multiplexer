import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";

/** How close to the bottom (px) still counts as "at the bottom". */
const BOTTOM_SLACK_PX = 48;

function distanceFromBottom(el: HTMLElement): number {
  return el.scrollHeight - el.scrollTop - el.clientHeight;
}

/**
 * Sticky-bottom scrolling for a growing list.
 *
 * While the user is at the bottom, new content keeps them there.  Once they
 * scroll up on purpose, their position holds until they scroll back down (or
 * call `jumpToBottom`), and `hasNew` says content arrived below them.
 *
 * Attach the returned `ref` to the scrolling element (a callback ref, so it
 * works when the element mounts after the first render).
 *
 * @param itemCount    the number of items; a rise counts as "new messages"
 * @param contentKey   anything else that grows the content in place (a
 *                     streamed message's length); follows it when pinned
 * @param resetKey     switching it (a new session) pins to the bottom again
 */
export function useStickToBottom(
  itemCount: number,
  contentKey: unknown,
  resetKey: unknown,
): { ref: (el: HTMLElement | null) => void; hasNew: boolean; isPinned: boolean; jumpToBottom: () => void } {
  const [el, setEl] = useState<HTMLElement | null>(null);
  const pinnedRef = useRef(true);
  const [isPinned, setIsPinned] = useState(true);
  const [hasNew, setHasNew] = useState(false);
  const lastCount = useRef(itemCount);

  const setPinned = useCallback((pinned: boolean) => {
    pinnedRef.current = pinned;
    setIsPinned(pinned);
    if (pinned) setHasNew(false);
  }, []);

  const scrollToBottom = useCallback(
    (behavior: ScrollBehavior) => {
      if (!el) return;
      el.scrollTo({ top: el.scrollHeight, behavior });
    },
    [el],
  );

  // The user's own scrolling decides whether we follow.
  useEffect(() => {
    if (!el) return;
    let lastTop = el.scrollTop;
    const onScroll = () => {
      // Only moving up lets go.  An image loading above the fold also leaves the
      // view short of the bottom, and its scroll event isn't the user's doing.
      const movedUp = el.scrollTop < lastTop;
      lastTop = el.scrollTop;
      const atBottom = distanceFromBottom(el) <= BOTTOM_SLACK_PX;
      if (atBottom && !pinnedRef.current) setPinned(true);
      else if (!atBottom && movedUp && pinnedRef.current) setPinned(false);
    };
    el.addEventListener("scroll", onScroll, { passive: true });
    return () => el.removeEventListener("scroll", onScroll);
  }, [el, setPinned]);

  // A new session (or the list first appearing) starts at the bottom.
  useLayoutEffect(() => {
    setPinned(true);
    lastCount.current = itemCount;
    scrollToBottom("instant" as ScrollBehavior);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [resetKey, el]);

  // New or growing content: follow it when pinned, otherwise flag it.
  useLayoutEffect(() => {
    const grew = itemCount > lastCount.current;
    lastCount.current = itemCount;
    if (pinnedRef.current) {
      scrollToBottom("instant" as ScrollBehavior);
    } else if (grew) {
      setHasNew(true);
    }
  }, [itemCount, contentKey, scrollToBottom]);

  // Images and code blocks can grow after they render; keep a pinned view down.
  useEffect(() => {
    if (!el || typeof ResizeObserver === "undefined") return;
    const ro = new ResizeObserver(() => {
      if (pinnedRef.current) scrollToBottom("instant" as ScrollBehavior);
    });
    for (const child of Array.from(el.children)) ro.observe(child);
    ro.observe(el);
    return () => ro.disconnect();
  }, [el, scrollToBottom, itemCount]);

  const jumpToBottom = useCallback(() => {
    setPinned(true);
    scrollToBottom("smooth");
  }, [setPinned, scrollToBottom]);

  return { ref: setEl, hasNew, isPinned, jumpToBottom };
}
