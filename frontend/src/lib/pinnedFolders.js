import { useCallback, useEffect, useState } from 'react';

// Library folders pinned to the sidebar, kept on this computer. Every place that shows pins listens for
// the same event, so pinning from the sidebar or from a context menu updates both at once.
const KEY = 'foldreel_library_pins';
const EVENT = 'foldreel-pins';

const read = () => {
  try {
    const v = JSON.parse(localStorage.getItem(KEY) || '[]');
    return Array.isArray(v) ? v.filter((x) => typeof x === 'string' && x) : [];
  } catch { return []; }
};

export function usePinnedFolders() {
  const [pins, setPins] = useState(read);
  useEffect(() => {
    const sync = () => setPins(read());
    window.addEventListener(EVENT, sync);
    window.addEventListener('storage', sync);
    return () => { window.removeEventListener(EVENT, sync); window.removeEventListener('storage', sync); };
  }, []);
  const toggle = useCallback((rel) => {
    const cur = read();
    const next = cur.includes(rel) ? cur.filter((x) => x !== rel) : [...cur, rel];
    try { localStorage.setItem(KEY, JSON.stringify(next)); } catch { /* storage unavailable */ }
    setPins(next);
    window.dispatchEvent(new Event(EVENT));
  }, []);
  return [pins, toggle];
}
