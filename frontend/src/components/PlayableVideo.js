import { useEffect, useRef, useState } from 'react';
import { Loader2 } from 'lucide-react';
import { useI18n } from '@/context/I18nProvider';
import { mediaUrl, playStatus, playUrl, thumbUrl } from '@/lib/api';

/**
 * A video that plays whatever it is. The file is tried as it is; when this app can not decode it (H.265 from a phone,
 * AVI, WMV, MOV with an odd codec...) a playable copy is made in the background, with its progress shown, and that
 * plays instead. `onFail` is called only when even that does not work.
 */
export default function PlayableVideo({ path, className = '', autoPlay = false, onFail, testId }) {
  const { t } = useI18n();
  const [mode, setMode] = useState('native'); // native | preparing | copy | failed
  const [pct, setPct] = useState(0);
  const failRef = useRef(onFail);
  failRef.current = onFail;

  useEffect(() => { setMode('native'); setPct(0); }, [path]);

  // Closing the viewer must hand the video's memory back at once: an element that is merely removed keeps its
  // decoder and read-ahead buffer until the browser gets round to collecting it (hundreds of MB for a 4K clip).
  const videoRef = useRef(null);
  useEffect(() => () => {
    const v = videoRef.current;
    if (v) { try { v.pause(); v.removeAttribute('src'); v.load(); } catch { /* already gone */ } }
  }, [mode, path]);

  // While the copy is being made, ask how far it is.
  useEffect(() => {
    if (mode !== 'preparing') return undefined;
    let stop = false;
    let timer;
    const tick = async () => {
      try {
        const st = await playStatus(path);
        if (stop) return;
        if (st.status === 'ready') { setMode('copy'); return; }
        if (st.status === 'error') { setMode('failed'); failRef.current?.(); return; }
        setPct(st.pct || 0);
      } catch {
        if (stop) return;
      }
      timer = setTimeout(tick, 800);
    };
    tick();
    return () => { stop = true; clearTimeout(timer); };
  }, [mode, path]);

  const cannotPlay = () => {
    if (mode === 'native') setMode('preparing');
    else { setMode('failed'); failRef.current?.(); }
  };

  if (mode === 'failed') return null;
  if (mode === 'preparing') {
    return (
      <div className={`flex flex-col items-center justify-center gap-3 text-white/80 ${className}`} role="status" data-testid="video-preparing">
        <img src={thumbUrl(path, 640)} alt="" className="max-w-full max-h-[60%] rounded-md opacity-60" draggable={false} onError={(e) => { e.currentTarget.style.display = 'none'; }} />
        <p className="flex items-center gap-2 text-sm"><Loader2 className="w-4 h-4 animate-spin" aria-hidden="true" />{t('library.preparing', { pct })}</p>
      </div>
    );
  }
  return (
    <video
      ref={videoRef} key={`${mode}:${path}`} src={mode === 'copy' ? playUrl(path) : mediaUrl(path)} poster={thumbUrl(path, 1600)}
      controls autoPlay={autoPlay} playsInline preload="metadata"
      className={className} data-testid={testId} onClick={(e) => e.stopPropagation()}
      onError={cannotPlay}
      // sound but no picture: the codec was refused after the file opened
      onLoadedMetadata={(e) => { if (e.currentTarget.videoWidth === 0) cannotPlay(); }}
    />
  );
}
