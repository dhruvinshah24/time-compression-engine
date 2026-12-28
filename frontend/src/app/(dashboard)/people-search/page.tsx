'use client';

import { useEffect, useState } from 'react';
import { Search, Upload, X, UserRound, Clock3, AlertCircle } from 'lucide-react';
import { API_BASE } from '@/lib/api/client';

type Video = { id: string; filename?: string; status?: string };
type Event = { id?: string; event_id?: string; event_type?: string; display_name?: string; start_ms?: number; timestamp_ms?: number; confidence?: number; evidence?: { clip_path?: string }; };
type Candidate = { person_label: string; similarity: number; crop_url?: string | null; face_visible?: boolean; activities: Event[] };
type SearchResult = { matched: boolean; score_kind: string; match: Candidate | null; candidates: Candidate[] };

export default function PeopleSearchPage() {
  const [videos, setVideos] = useState<Video[]>([]);
  const [videoId, setVideoId] = useState('');
  const [photo, setPhoto] = useState<File | null>(null);
  const [preview, setPreview] = useState('');
  const [result, setResult] = useState<SearchResult | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');

  useEffect(() => {
    fetch(`${API_BASE}/videos/`).then(r => r.json()).then((rows: Video[]) => {
      // Show newest uploaded videos first so the current video is selected by default
      const available = rows.filter(v => v.id).slice().reverse();
      setVideos(available);
      if (available[0]) setVideoId(available[0].id);
    }).catch(() => setError('Could not load processed videos.'));
  }, []);

  function chooseFile(file?: File) {
    setResult(null); setError('');
    if (!file) return;
    if (!['image/jpeg', 'image/png', 'image/webp'].includes(file.type)) { setError('Choose a JPEG, PNG, or WebP photo.'); return; }
    if (file.size > 8 * 1024 * 1024) { setError('The photo must be 8 MB or smaller.'); return; }
    setPhoto(file); setPreview(URL.createObjectURL(file));
  }

  async function search() {
    if (!photo || !videoId) return;
    setBusy(true); setError(''); setResult(null);
    const form = new FormData(); form.append('video_id', videoId); form.append('photo', photo);
    try {
      const response = await fetch(`${API_BASE}/timeline/search-person`, { method: 'POST', body: form });
      const body = await response.json();
      if (!response.ok) throw new Error(body.detail || 'Search failed.');
      setResult(body);
    } catch (e) { setError(e instanceof Error ? e.message : 'Search failed.'); }
    finally { setBusy(false); }
  }

  return <div className="max-w-4xl mx-auto space-y-6">
    <div><p className="text-xs uppercase tracking-widest text-indigo-300">People</p><h1 className="text-3xl font-bold mt-2">Search by photo</h1><p className="text-sm text-slate-400 mt-2">Compare a reference image with people already tracked in a processed video.</p></div>
    <section className="surface-card rounded-2xl p-6 space-y-5">
      <label className="block text-xs text-slate-400">Processed video<select value={videoId} onChange={e => { setVideoId(e.target.value); setResult(null); }} className="mt-2 w-full rounded-xl bg-[#0d1218] border border-white/10 p-3 text-sm text-white">{videos.map(v => <option key={v.id} value={v.id}>{v.filename || v.id}</option>)}</select></label>
      <div className="flex flex-wrap items-center gap-5">
        {preview ? <div className="relative"><img src={preview} alt="Reference photo preview" className="w-28 h-32 object-cover rounded-xl"/><button onClick={() => { URL.revokeObjectURL(preview); setPhoto(null); setPreview(''); setResult(null); }} aria-label="Remove photo" className="absolute -top-2 -right-2 bg-slate-800 p-1 rounded-full"><X size={16}/></button></div> : <label className="flex cursor-pointer items-center gap-3 rounded-xl border border-dashed border-white/20 p-6 text-sm text-slate-300"><Upload size={18}/> Choose a photo<input type="file" accept="image/jpeg,image/png,image/webp" className="sr-only" onChange={e => chooseFile(e.target.files?.[0])}/></label>}
        <button disabled={!photo || !videoId || busy} onClick={search} className="flex items-center gap-2 rounded-xl bg-indigo-600 px-5 py-3 text-sm font-semibold disabled:opacity-40"><Search size={16}/>{busy ? 'Searching…' : 'Search people'}</button><span className="text-xs text-slate-500">JPEG, PNG, WebP · up to 8 MB</span>
      </div>
      {error && <p role="alert" className="flex gap-2 text-sm text-rose-300"><AlertCircle size={17}/>{error}</p>}
    </section>
    {result && <section className="space-y-4"><div><h2 className="text-xl font-semibold">{result.matched ? 'Candidate match' : 'No reliable match'}</h2><p className="text-xs text-slate-500 mt-1">Similarity is a visual comparison score, not a probability. Review candidates before drawing conclusions.</p></div>
      {(result.matched && result.match ? [result.match] : result.candidates).map(candidate => <article key={candidate.person_label} className="surface-card rounded-2xl p-5 space-y-4"><div className="flex items-center gap-4">{candidate.face_visible && candidate.crop_url ? <img src={candidate.crop_url} alt={`${candidate.person_label} face-visible gallery portrait`} className="w-16 h-20 object-cover rounded-lg"/> : <div className="w-16 h-20 rounded-lg border border-white/10 bg-white/[.03] flex flex-col items-center justify-center gap-1 text-slate-500"><UserRound size={20}/><span className="text-[9px] text-center">Face not visible</span></div>}<div><h3 className="font-semibold">{candidate.person_label}{result.matched ? ' · candidate' : ''}</h3><p className="text-xs text-slate-400 mt-1">Similarity {candidate.similarity.toFixed(3)} · review manually</p></div></div>{candidate.activities.length ? <div className="space-y-2">{candidate.activities.map((event,i) => <div key={`${event.event_type}-${event.start_ms}-${i}`} className="flex justify-between gap-4 border-t border-white/[.07] pt-2 text-sm"><span>{event.display_name || (event.event_type || '').replaceAll('_',' ')}</span><span className="flex items-center gap-2 text-slate-400 whitespace-nowrap"><Clock3 size={13}/>{((event.start_ms ?? event.timestamp_ms ?? 0)/1000).toFixed(1)}s{(event.id || event.event_id) && <a className="text-indigo-300 hover:text-indigo-200" href={`${API_BASE}/events/${event.id || event.event_id}/clip`} target="_blank" rel="noreferrer">Clip</a>}</span></div>)}</div> : <p className="text-sm text-slate-400">No timeline events are linked to this person.</p>}</article>)}
    </section>}
  </div>;
}
