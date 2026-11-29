import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Check, EyeOff, FileWarning, Film, FolderOpen, Loader2, RefreshCw, Trash2, X } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Progress } from '@/components/ui/progress';
import { Switch } from '@/components/ui/switch';
import { Segmented } from '@/components/kit';
import { libraryApi, thumbUrl } from '@/lib/api';
import { formatSize } from '@/lib/utils';

const byName = (a, b) => a.name.localeCompare(b.name, undefined, { numeric: true, sensitivity: 'base' });
const SORTS = {
  type: (a, b) => (a.kind === b.kind ? 0 : a.kind === 'video' ? -1 : 1) || (a.ext || '').localeCompare(b.ext || '') || byName(a, b),
  name: byName,
  size: (a, b) => b.size - a.size || byName(a, b),
  mtime: (a, b) => b.mtime - a.mtime || byName(a, b),
};

function Cover({ file }) {
  const [broken, setBroken] = useState(false);
  if (broken) return <span className="w-full h-full flex items-center justify-center"><FileWarning className="w-8 h-8 text-muted-foreground" aria-hidden="true" /></span>;
  return <img src={thumbUrl(file.path, 640)} alt="" loading="lazy" draggable={false} onError={() => setBroken(true)} className="w-full h-full object-cover" />;
}

/**
 * Files that will not open or play properly: a picture cut short, a video that never finished downloading.
 * Looks at what it has not seen yet each time the page opens. Tick the broken ones and delete them, or keep
 * the ones that are fine (they are not listed again).
 */
export default function Corrupted({ version, onDelete, onOpen, t, fmt }) {
  const [data, setData] = useState(null);
  const [error, setError] = useState(false);
  const [sel, setSel] = useState(() => new Set());
  const [deep, setDeep] = useState(false);
  const [sort, setSort] = useState(() => { try { return localStorage.getItem('foldreel_corrupt_sort') || 'type'; } catch { return 'type'; } });
  const [kind, setKind] = useState('all');
  const timer = useRef(null);
  const started = useRef(false);

  const changeSort = (v) => { setSort(v); try { localStorage.setItem('foldreel_corrupt_sort', v); } catch { /* ignore */ } };

  const load = useCallback(async () => {
    try {
      const d = await libraryApi.corrupted();
      setData(d); setError(false);
      return d;
    } catch {
      setError(true);
      return null;
    }
  }, []);

  // While a scan runs, ask how far it is a few times a second.
  const poll = useCallback(() => {
    clearTimeout(timer.current);
    timer.current = setTimeout(async () => {
      const d = await load();
      if (d?.running) poll();
      else setSel((prev) => new Set([...prev].filter((p) => d?.files.some((f) => f.path === p))));
    }, 700);
  }, [load]);

  const scan = useCallback(async (full) => {
    try {
      await libraryApi.corruptScan(full);
      await load();
      poll();
    } catch { setError(true); }
  }, [load, poll]);

  useEffect(() => {
    load().then((d) => {
      if (!started.current) { started.current = true; scan(false); } else if (d?.running) poll();
    });
    return () => clearTimeout(timer.current);
  }, [load, scan, poll, version]);

  const all = data?.files || [];
  const counts = useMemo(() => ({ all: all.length, image: all.filter((f) => f.kind === 'image').length, video: all.filter((f) => f.kind === 'video').length }), [all]);
  const shown = useMemo(() => all.filter((f) => kind === 'all' || f.kind === kind).sort(SORTS[sort] || SORTS.type), [all, kind, sort]);
  const sections = useMemo(() => {
    if (sort !== 'type') return [{ key: 'all', title: '', files: shown }];
    return [
      { key: 'video', title: t('library.kind.video'), files: shown.filter((f) => f.kind === 'video') },
      { key: 'image', title: t('library.kind.image'), files: shown.filter((f) => f.kind !== 'video') },
    ].filter((s) => s.files.length);
  }, [shown, sort, t]);

  const toggle = (p) => setSel((prev) => { const n = new Set(prev); if (n.has(p)) n.delete(p); else n.add(p); return n; });
  const allOn = shown.length > 0 && shown.every((f) => sel.has(f.path));
  const chosen = all.filter((f) => sel.has(f.path));
  const freed = chosen.reduce((sum, f) => sum + f.size, 0);
  const keep = async (paths) => {
    try { await libraryApi.corruptDismiss(paths); } catch { setError(true); return; }
    setSel((prev) => new Set([...prev].filter((p) => !paths.includes(p))));
    load();
  };

  if (error && !data) return <p className="py-16 text-center text-sm text-muted-foreground">{t('library.corruptFailed')}</p>;
  if (!data) {
    return (
      <p className="py-16 flex items-center justify-center gap-2 text-sm text-muted-foreground" role="status">
        <Loader2 className="w-4 h-4 animate-spin" aria-hidden="true" />
      </p>
    );
  }

  const pct = data.total ? Math.round((data.done * 100) / data.total) : 0;
  const canReveal = typeof window !== 'undefined' && window.electronAPI?.showInFolder;
  let index = -1; // position among what is shown, for the viewer

  return (
    <div data-testid="library-corrupted">
      {/* stays at the top while the list scrolls, so deleting never means scrolling back up */}
      <div className="sticky top-0 z-20 -mt-1 pt-1 pb-3 bg-background/95 backdrop-blur space-y-2.5 border-b border-border/60 mb-4" data-testid="library-corrupt-bar">
        <div className="flex items-center gap-3 flex-wrap min-h-8">
          {data.running ? (
            <div className="flex items-center gap-3 flex-1 min-w-[260px]" role="status" data-testid="library-corrupt-progress">
              <Progress value={pct} className="h-2 flex-1" />
              <span className="text-xs tabular-nums text-muted-foreground whitespace-nowrap">{t('library.corruptChecking', { done: data.done, total: data.total })}</span>
              <Button size="sm" variant="ghost" className="h-8" onClick={() => libraryApi.corruptStop()}><X className="w-3.5 h-3.5 me-1.5" aria-hidden="true" />{t('library.corruptStop')}</Button>
            </div>
          ) : (
            <>
              <p className="text-[13px] font-medium" data-testid="library-corrupt-summary">
                {all.length ? t('library.corruptSummary', { count: all.length }) : t('library.corruptNone', { count: data.checked })}
              </p>
              <Button size="sm" variant="outline" className="h-8" onClick={() => scan(deep)} data-testid="library-corrupt-recheck">
                <RefreshCw className="w-3.5 h-3.5 me-1.5" aria-hidden="true" />{t('library.corruptRecheck')}
              </Button>
              <label className="flex items-center gap-2 text-xs text-muted-foreground cursor-pointer">
                <Switch checked={deep} onCheckedChange={setDeep} aria-label={t('library.corruptDeep')} data-testid="library-corrupt-deep" />
                {t('library.corruptDeep')}
              </label>
            </>
          )}
          {all.length > 0 && (
            <div className="flex items-center gap-2 ms-auto">
              <Button size="sm" variant="ghost" className="h-8" onClick={() => setSel(allOn ? new Set() : new Set(shown.map((f) => f.path)))}>
                {allOn ? t('library.corruptNoneSel') : t('library.corruptAll')}
              </Button>
              <Button size="sm" variant="outline" className="h-8" disabled={sel.size === 0} onClick={() => keep([...sel])} data-testid="library-corrupt-keep">
                <EyeOff className="w-3.5 h-3.5 me-1.5" aria-hidden="true" />{t('library.corruptKeepSel', { count: sel.size })}
              </Button>
              <Button
                size="sm" variant="destructive" className="h-8" disabled={sel.size === 0} data-testid="library-corrupt-delete"
                onClick={() => onDelete([...sel], () => { setSel(new Set()); load(); })}
              >
                <Trash2 className="w-3.5 h-3.5 me-1.5" aria-hidden="true" />{t('library.dupDelete', { count: sel.size, size: formatSize(freed) })}
              </Button>
            </div>
          )}
        </div>
        {all.length > 0 && (
          <div className="flex items-center gap-3 flex-wrap">
            <Segmented
              label={t('library.kindLabel')} value={kind} onChange={setKind}
              options={[
                { value: 'all', label: t('library.kind.all'), count: counts.all },
                { value: 'video', label: t('library.kind.video'), count: counts.video },
                { value: 'image', label: t('library.kind.image'), count: counts.image },
              ].filter((o) => o.value === 'all' || o.count > 0)}
            />
            <Segmented
              label={t('library.sort.label')} value={sort} onChange={changeSort}
              options={['type', 'name', 'size', 'mtime'].map((k) => ({ value: k, label: t(`library.sort.${k}`) }))}
            />
          </div>
        )}
      </div>

      {!data.running && all.length === 0 && (
        <div className="py-12 text-center text-sm text-muted-foreground">
          <Check className="w-6 h-6 mx-auto mb-2" aria-hidden="true" />{t('library.corruptNoneBody')}
        </div>
      )}

      {sections.map((sec) => (
        <section key={sec.key} className="mb-6">
          {sec.title && (
            <h2 className="mb-2.5 text-[13px] font-semibold">
              {sec.title}<span className="ms-2 font-normal text-muted-foreground tabular-nums">{sec.files.length}</span>
            </h2>
          )}
          <ul className="grid gap-4 grid-cols-[repeat(auto-fill,minmax(230px,1fr))]">
            {sec.files.map((f) => {
              index += 1;
              const at = index;
              const on = sel.has(f.path);
              return (
                <li key={f.path} className={`rounded-xl border overflow-hidden bg-card flex flex-col ${on ? 'border-destructive ring-1 ring-destructive' : 'border-border'}`} data-testid="library-corrupt-file">
                  <div className="relative aspect-[4/3] bg-muted">
                    <button type="button" className="absolute inset-0 w-full h-full" onClick={() => onOpen?.(shown, at)} aria-label={f.name}>
                      <Cover file={f} />
                    </button>
                    {on && <span className="absolute inset-0 bg-destructive/15 pointer-events-none" aria-hidden="true" />}
                    <button
                      type="button" role="checkbox" aria-checked={on} aria-label={t('library.select', { name: f.name })}
                      onClick={() => toggle(f.path)}
                      className={`absolute start-2 top-2 w-6 h-6 rounded-full border-2 flex items-center justify-center ${on ? 'bg-destructive border-destructive text-white' : 'bg-black/40 border-white/80 text-transparent hover:text-white/70'}`}
                    >
                      <Check className="w-3.5 h-3.5" aria-hidden="true" />
                    </button>
                    {f.kind === 'video' && <span className="absolute end-2 bottom-2 rounded bg-black/60 text-white p-1 pointer-events-none" aria-hidden="true"><Film className="w-3.5 h-3.5" /></span>}
                  </div>
                  <div className="p-3 flex-1 flex flex-col gap-1 min-w-0">
                    <p className="text-[13px] font-medium truncate" title={f.name}>{f.name}</p>
                    <p className="text-xs text-destructive line-clamp-2" title={f.reason}>{f.reason}</p>
                    <p className="text-[11px] text-muted-foreground truncate" title={f.folder}>{f.folder || t('library.rootName')} · {formatSize(f.size)} · {fmt(f.mtime)}</p>
                    <div className="mt-auto pt-2 flex items-center gap-2">
                      <Button size="sm" variant="outline" className="h-8 flex-1" onClick={() => keep([f.path])} title={t('library.corruptKeepHint')} data-testid="library-corrupt-keep-one">
                        <EyeOff className="w-3.5 h-3.5 me-1.5" aria-hidden="true" />{t('library.corruptKeep')}
                      </Button>
                      {canReveal && (
                        <Button size="icon" variant="ghost" className="h-8 w-8 shrink-0" onClick={() => window.electronAPI.showInFolder(f.path)} title={t('library.showInFolder')} aria-label={t('library.showInFolder')}>
                          <FolderOpen className="w-4 h-4" aria-hidden="true" />
                        </Button>
                      )}
                    </div>
                  </div>
                </li>
              );
            })}
          </ul>
        </section>
      ))}
    </div>
  );
}
