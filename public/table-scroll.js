(() => {
  const threshold = 6;
  const interactive = "a[href], button, input, label, select, summary, textarea, [contenteditable], [role='button'], [role='link'], [tabindex]";

  for (const scroller of document.querySelectorAll("[data-drag-scroll]")) {
    let gesture = null;
    let suppressClickUntil = 0;

    function finish() {
      if (!gesture) return;
      const { pointerId } = gesture;
      gesture = null;
      scroller.classList.remove("is-dragging");
      if (scroller.hasPointerCapture(pointerId)) scroller.releasePointerCapture(pointerId);
    }

    scroller.addEventListener("pointerdown", event => {
      suppressClickUntil = 0;
      if (event.target === scroller || event.pointerType !== "mouse" || !event.isPrimary || event.button !== 0 ||
          event.altKey || event.ctrlKey || event.metaKey || event.shiftKey ||
          scroller.scrollWidth <= scroller.clientWidth) return;
      const control = event.target.closest(interactive);
      if (control && control !== scroller) return;
      gesture = { pointerId: event.pointerId, x: event.clientX, y: event.clientY,
        scrollLeft: scroller.scrollLeft, dragging: false };
    });

    window.addEventListener("pointermove", event => {
      if (gesture?.pointerId !== event.pointerId) return;
      if ((event.buttons & 1) === 0) {
        finish();
        return;
      }
      const deltaX = event.clientX - gesture.x;
      if (!gesture.dragging) {
        const deltaY = event.clientY - gesture.y;
        if (Math.abs(deltaY) >= threshold && Math.abs(deltaY) >= Math.abs(deltaX)) {
          finish();
          return;
        }
        if (Math.abs(deltaX) < threshold) return;
        gesture.dragging = true;
        scroller.setPointerCapture(event.pointerId);
        scroller.classList.add("is-dragging");
        const selection = window.getSelection();
        if (selection && scroller.contains(selection.anchorNode) && scroller.contains(selection.focusNode)) {
          selection.removeAllRanges();
        }
      }
      event.preventDefault();
      scroller.scrollLeft = gesture.scrollLeft - deltaX;
    });

    window.addEventListener("pointerup", event => {
      if (gesture?.pointerId !== event.pointerId) return;
      if (gesture.dragging) suppressClickUntil = performance.now() + 250;
      finish();
    });
    function cancel(event) {
      if (gesture?.pointerId === event.pointerId) finish();
    }
    window.addEventListener("pointercancel", cancel);
    window.addEventListener("blur", finish);
    scroller.addEventListener("lostpointercapture", cancel);
    scroller.addEventListener("dragstart", event => {
      if (gesture) event.preventDefault();
    });
    scroller.addEventListener("click", event => {
      if (event.detail === 0 || performance.now() >= suppressClickUntil) return;
      event.preventDefault();
      event.stopImmediatePropagation();
      suppressClickUntil = 0;
    }, true);
  }
})();
