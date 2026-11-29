import { useEffect, useRef } from 'react';
import { Check, ChevronLeft, ChevronRight, ExternalLink, Trash2, X } from 'lucide-react';
import { Button } from '@/components/ui/button';
import PlayableVideo from '@/components/PlayableVideo';
import { mediaUrl, thumbUrl } from '@/lib/api';
import { isElectron } from '@/lib/electron';
import { formatSize } from '@/lib/utils';

/**
 * The files of one set of identical copies side by side at full size, so which one to keep is a look rather than
 * a guess. "Keep this one" marks every other copy for deletion; the marks are the same ones the list shows.
 */
export default function CompareDialog({ groups, index, onIndex, sel, toggle, keepOnly, onClose, t, fmt }) {
  const group = groups[index];
  const closeRef = useRef(null);

  useEffect(() => {
    closeRef.current?.focus();
    const onKey = (e) => {
      const inVideo = !!e.target?.closest?.('video');
      if (e.key === 'Escape') { e.stopPropagation(); onClose(); }
      else if (e.key === 'ArrowLeft' && index > 0 && !inVideo) onIndex(index - 1);
      else if (e.key === 'ArrowRight' && index < groups.length - 1 && !inVideo) onIndex(index + 1);
    };
    window.addEventListener('keydown', onKey, true);
    return () => window.removeEventListener('keydown', onKey, true);
  }, [index, groups.length, onIndex, onClose]);

  if (!group) return null;
  const files = group.files;

  return (
    <div role="dialog" aria-modal="true" aria-label={t('library.compare')} className="fixed inset-x-0 bottom-0 top-[var(--titlebar-h,0px)] z-[60] flex flex-col bg-background" data-testid="library-compare">
      <div className="flex items-center gap-2 h-14 px-4 shrink-0 border-b border-border">
        <Button size="icon" variant="ghost" className="h-8 w-8" disabled={index === 0} onClick={() => onIndex(index - 1)} title={t('library.comparePrev')} aria-label={t('library.comparePrev')}>
          <ChevronLeft className="w-4 h-4 rtl:rotate-180" aria-hidden="true" />
        </Button>
        <p className="text-sm font-medium tabular-nums">{t('library.compareSet', { n: index + 1, total: groups.length })}</p>
        <Button size="icon" variant="ghost" className="h-8 w-8" disabled={index >= groups.length - 1} onClick={() => onIndex(index + 1)} title={t('library.compareNext')} aria-label={t('library.compareNext')}>
          <ChevronRight className="w-4 h-4 rtl:rotate-180" aria-hidden="true" />
        </Button>
        <p className="text-xs text-muted-foreground truncate">{t('library.dupSet', { count: files.length, size: formatSize(group.size) })}</p>
        <Button ref={closeRef} size="sm" className="h-8 ms-auto" onClick={onClose}><X className="w-3.5 h-3.5 me-1.5" aria-hidden="true" />{t('library.compareDone')}</Button>
      </div>

      <div className="flex-1 min-h-0 overflow-x-auto p-4">
        <div className="h-full flex gap-4" style={{ minWidth: files.length > 3 ? `${files.length * 340}px` : undefined }}>
          {files.map((f, i) => {
            const marked = sel.has(f.path);
            return (
              <div key={f.path} className={`flex-1 min-w-[300px] min-h-0 flex flex-col rounded-xl border bg-card overflow-hidden ${marked ? 'border-destructive ring-1 ring-destructive' : 'border-border'}`} data-testid="library-compare-file">
                <div className="relative flex-1 min-h-0 bg-black/90 flex items-center justify-center">
                  {f.kind === 'video'
                    ? <PlayableVideo path={f.path} className="max-w-full max-h-full" />
                    : <img src={mediaUrl(f.path)} alt={f.name} draggable={false} className="max-w-full max-h-full object-contain"
                      onError={(e) => { if (!e.currentTarget.dataset.fell) { e.currentTarget.dataset.fell = '1'; e.currentTarget.src = thumbUrl(f.path, 1600); } }} />}
                  {i === 0 && <span className="absolute start-2 top-2 rounded bg-black/70 text-white text-[10px] px-1.5 py-0.5">{t('library.dupOldest')}</span>}
                  {marked && <span className="absolute end-2 top-2 rounded bg-destructive text-white text-[11px] px-2 py-0.5">{t('library.compareMarked')}</span>}
                </div>
                <div className="p-3 space-y-2">
                  <p className="text-[13px] font-medium truncate" title={f.name}>{f.name}</p>
                  <dl className="grid grid-cols-[auto_1fr] gap-x-3 gap-y-0.5 text-xs">
                    <dt className="text-muted-foreground">{t('library.compareFolder')}</dt><dd className="truncate" title={f.folder}>{f.folder || t('library.rootName')}</dd>
                    <dt className="text-muted-foreground">{t('library.compareDate')}</dt><dd className="truncate">{fmt(f.mtime)}</dd>
                    <dt className="text-muted-foreground">{t('library.compareSize')}</dt><dd>{formatSize(f.size)}</dd>
                  </dl>
                  <div className="flex items-center gap-2 pt-1">
                    <Button size="sm" variant="outline" className="h-8 flex-1" onClick={() => keepOnly(group, f.path)} data-testid="library-compare-keep">
                      <Check className="w-3.5 h-3.5 me-1.5" aria-hidden="true" />{t('library.compareKeep')}
                    </Button>
                    <Button size="sm" variant={marked ? 'destructive' : 'outline'} className="h-8 flex-1" onClick={() => toggle(f.path)} aria-pressed={marked} data-testid="library-compare-delete">
                      <Trash2 className="w-3.5 h-3.5 me-1.5" aria-hidden="true" />{t('library.compareDelete')}
                    </Button>
                    {isElectron && (
                      <Button size="icon" variant="ghost" className="h-8 w-8 shrink-0" onClick={() => window.electronAPI.openPath(f.path)} title={t('library.compareOpen')} aria-label={t('library.compareOpen')}>
                        <ExternalLink className="w-4 h-4" aria-hidden="true" />
                      </Button>
                    )}
                  </div>
                </div>
              </div>
            );
          })}
        </div>
      </div>
    </div>
  );
}
