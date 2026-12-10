import React, { useEffect, useRef, useState } from 'react';
import { createRoot } from 'react-dom/client';
import './style.css';

function Icon({ name }) {
  const paths = {
    video: <><rect x="2.5" y="4" width="19" height="16" rx="3"/><path d="m10 8 6 4-6 4Z"/></>,
    audio: <><path d="M3 14v-2a9 9 0 0 1 18 0v2"/><rect x="3" y="12" width="5" height="8" rx="2"/><rect x="16" y="12" width="5" height="8" rx="2"/></>,
    download: <path d="M12 3v12m-4-4 4 4 4-4M4 16v4h16v-4"/>,
  };
  return <svg aria-hidden="true" width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" strokeLinejoin="round">{paths[name]}</svg>;
}

function size(bytes) {
  if (bytes == null) return 'Size unavailable';
  if (bytes >= 1e9) return (bytes / 1e9).toFixed(2) + ' GB';
  if (bytes >= 1e6) return (bytes / 1e6).toFixed(2) + ' MB';
  if (bytes >= 1e3) return (bytes / 1e3).toFixed(2) + ' kB';
  return bytes + ' B';
}

function time(seconds) {
  const value = Math.max(0, Math.round(seconds));
  const parts = [Math.floor(value / 3600), Math.floor(value / 60) % 60, value % 60];
  if (!parts[0]) parts.shift();
  return parts.map((part, i) => i === 0 ? part : String(part).padStart(2, '0')).join(':');
}

async function requestJson(path, data, signal) {
  let response;
  try {
    response = await fetch('/api/' + path, data ? {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(data),
      signal,
    } : { signal, cache: 'no-store' });
  } catch (error) {
    if (signal?.aborted) throw error;
    throw new Error('Could not reach the local downloader. Check that Flask is running.');
  }
  const body = await response.json().catch(() => ({}));
  if (!response.ok || !Object.keys(body).length) {
    throw new Error(body.error || 'The local downloader returned an unexpected response.');
  }
  return body;
}

function PreparationPopup({ downloads }) {
  const states = {
    queued: 'Waiting to start',
    preparing: 'Opening YouTube streams',
    downloading: 'Receiving media from YouTube',
    processing: 'Merging video and audio',
  };

  return <aside className="preparation-popup" aria-labelledby="preparation-title">
    <div className="preparation-heading">
      <span className="preparation-spinner" aria-hidden="true" />
      <h3 id="preparation-title">Preparing download</h3>
    </div>
    <ul className="preparation-list">
      {Object.entries(downloads).map(([url, job]) => <li key={url}>
        <strong>{job.label}</strong>
        <p role="status">{states[job.state] || states.preparing}</p>
        {job.state === 'downloading' && job.percent != null &&
          <progress aria-label={job.label + ' preparation progress'} max="100" value={job.percent} />}
        {job.state === 'downloading' && (job.speed > 0 || job.eta > 0) &&
          <p className="preparation-metrics">
            {[job.speed > 0 && size(job.speed) + '/s', job.eta > 0 && 'About ' + time(job.eta) + ' left']
              .filter(Boolean).join('  /  ')}
          </p>}
      </li>)}
    </ul>
    <p>Keep this tab open. Your browser will start saving the file when it?s ready.</p>
  </aside>;
}

function Downloader({ kind }) {
  const video = kind === 'video';
  const format = video ? 'MP4' : 'MP3';
  const [url, setUrl] = useState('');
  const [preview, setPreview] = useState(null);
  const [error, setError] = useState('');
  const [loading, setLoading] = useState(false);

  const lastDownload = useRef(null);
  const preparing = useRef(new Map());
  const [pending, setPending] = useState({});

  useEffect(() => () => {
    for (const controller of preparing.current.values()) controller.abort();
  }, []);

  async function prepareDownload(option, url) {
    if (preparing.current.has(url)) return;
    const controller = new AbortController();
    preparing.current.set(url, controller);
    const label = option.label + ' | ' + preview.title;
    setPending(current => ({ ...current, [url]: { label, state: 'queued' } }));
    setError('');
    try {
      const { id } = await requestJson('download', { id: preview.id, quality: option.quality }, controller.signal);
      while (!controller.signal.aborted) {
        const job = await requestJson('jobs/' + id, undefined, controller.signal);
        if (job.state === 'error') throw new Error(job.error || 'Could not prepare the download.');
        if (job.state === 'ready') {
          const link = document.createElement('a');
          link.href = '/api/jobs/' + id + '/file';
          link.download = job.filename;
          document.body.append(link);
          link.click();
          link.remove();
          return;
        }
        setPending(current => ({ ...current, [url]: { ...job, label } }));
        await new Promise(resolve => setTimeout(resolve, 1000));
      }
    } catch (failure) {
      if (!controller.signal.aborted) setError(failure.message);
    } finally {
      preparing.current.delete(url);
      if (!controller.signal.aborted) {
        setPending(current => {
          const remaining = { ...current };
          delete remaining[url];
          return remaining;
        });
      }
    }
  }

  function startDownload(event, option) {
    const url = event.currentTarget.href;
    const now = performance.now();
    if (lastDownload.current?.url === url && now - lastDownload.current.time < 750) {
      event.preventDefault();
      return;
    }
    lastDownload.current = { url, time: now };
    if (option.prepareFirst) {
      event.preventDefault();
      prepareDownload(option, url);
    }
  }

  async function inspect(event) {
    event.preventDefault();
    setLoading(true);
    setPreview(null);
    setError('');
    try {
      setPreview(await requestJson('inspect', { url, kind }));
    } catch (failure) {
      setError(failure.message);
    } finally {
      setLoading(false);
    }
  }

  return <section className="panel" aria-labelledby={kind + '-title'}>
    <div className="panel-heading">
      <span className="panel-icon"><Icon name={kind} /></span>
      <h2 id={kind + '-title'}>{video ? 'Video downloader' : 'Audio downloader'}</h2>
      <span className="format">{format}</span>
    </div>
    <p className="description">{video ? 'Save video in its original quality.' : 'Save the audio track as an MP3.'}</p>
    <form onSubmit={inspect}>
      <label htmlFor={kind + '-url'}>YouTube URL</label>
      <div className="input-row">
        <input id={kind + '-url'} type="url" placeholder="https://www.youtube.com/watch?v=…" required value={url}
          disabled={loading} onChange={event => { setUrl(event.target.value); setPreview(null); setError(''); }} />
        <button className="primary" disabled={loading}>{loading ? 'Checking…' : 'Check link'}</button>
      </div>
    </form>
    {Object.keys(pending).length > 0 && <PreparationPopup downloads={pending} />}
    {error && <p className="error" role="alert">{error}</p>}
    {preview && <div className="results" aria-live="polite">
      <div className="preview">
        {preview.thumbnail && <img src={preview.thumbnail} alt="" referrerPolicy="no-referrer" />}
        <div><h3>{preview.title}</h3>{preview.duration != null && <span>{time(preview.duration)}</span>}</div>
      </div>
      {preview.incompleteFormats && <p className="description" role="status">YouTube verification was incomplete. Some qualities may be missing.</p>}
      {preview.options.length ? <>
        <div className="quality-heading"><h3>Available quality</h3><span>File size</span></div>
        <ul className="qualities">{preview.options.map(option => <li key={option.quality}>
          <div><strong>{option.label}</strong>{video && (option.fps > 0 || option.hdr) &&
            <small>{[option.fps > 0 && option.fps + ' fps', option.hdr && 'HDR'].filter(Boolean).join(' · ')}</small>}</div>
          <span className="size" title={option.estimated && option.bytes != null ? 'Estimated file size' : undefined}>
            {option.estimated && option.bytes != null ? '≈ ' : ''}{size(option.bytes)}
          </span>
          <a className="download" download onClick={event => startDownload(event, option)}
            href={'/api/download?' + new URLSearchParams({ id: preview.id, quality: option.quality })}
            aria-label={'Download ' + format + ' at ' + option.label}><Icon name="download" />Download</a>
        </li>)}</ul>
      </> : <p className="description">{video ? 'No compatible MP4 resolutions are available for this link.' : 'No separate audio stream is available for this link.'}</p>}
    </div>}
  </section>;
}

function App() {
  return <>
    <header className="top"><div className="wrap brand"><Icon name="download" /> Local Downloader</div></header>
    <main className="wrap">
      <h1>YouTube Downloader</h1>
      <p className="intro">Download videos and audio through your browser.</p>
      <div className="panels"><Downloader kind="video" /><Downloader kind="audio" /></div>
      <footer>Download only content you own or have permission to download.</footer>
    </main>
  </>;
}

createRoot(document.getElementById('root')).render(<App />);
