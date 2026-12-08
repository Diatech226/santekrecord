import { useEffect, useRef, useState } from 'react';
import { resolveHackRFSelection } from '../services/deviceReconciliation';
import { api, liveAudioUrl } from '../services/api';
import { AppSettings, HackRFRecordingMode, HackRFScanAction, MonitorUpdate } from '../types';

interface Props {
  settings: AppSettings;
  telemetry: MonitorUpdate | null;
  onTuned: (settings: AppSettings, update: MonitorUpdate) => void;
  onUpdate: (update: MonitorUpdate) => void;
  onStop: () => Promise<void>;
}

export function HackRFControls({ settings, telemetry, onTuned, onUpdate, onStop }: Props) {
  const [devices, setDevices] = useState<{ serial: string; label: string }[]>([]);
  const [serial, setSerial] = useState(settings.hackrf_serial ?? '');
  const [mhz, setMhz] = useState(String((settings.frequency_hz ?? 145000000) / 1e6));
  const [startMhz, setStartMhz] = useState(mhz);
  const [endMhz, setEndMhz] = useState(String(Math.min(6000, Number(mhz) + 0.1)));
  const [stepKhz, setStepKhz] = useState('12.5');
  const [hangMs, setHangMs] = useState('900');
  const [signalDbfs, setSignalDbfs] = useState('-48');
  const [receiverMode, setReceiverMode] = useState<'fixed' | 'scan'>(telemetry?.hackrf_scan ? 'scan' : 'fixed');
  const [alertsReady, setAlertsReady] = useState(false);
  const alertAudio = useRef<AudioContext | null>(null);
  const lastAlert = useRef<number | null>(null);
  const [busy, setBusy] = useState(false);
  const [listening, setListening] = useState(false);
  const [error, setError] = useState('');
  const playback = useRef<{ context: AudioContext; socket: WebSocket } | null>(null);
  const applied = telemetry?.applied_frequency_hz;
  const recording = Boolean(telemetry?.recording && applied);
  const receiving = Boolean(applied);
  const recordReady = Boolean(telemetry?.hackrf_record_ready);
  const scan = telemetry?.hackrf_scan;
  const recordMode = telemetry?.hackrf_record_mode ?? settings.hackrf_record_mode ?? 'auto';
  const confirmation = telemetry?.hackrf_confirmation;
  const fixedFrequency = scan ? null : (applied ?? telemetry?.hackrf_configured_frequency_hz);
  const fixedReception = !scan && receiving;
  const displayMode = receiving ? (scan ? 'scan' : 'fixed') : receiverMode;
  const scanStart = scan?.start_hz;
  const scanEnd = scan?.end_hz;
  const scanStep = scan?.step_hz;
  const scanHang = scan?.hang_ms;
  const scanThreshold = scan?.signal_dbfs;
  let receiveStatus = '';
  if (telemetry?.manual_recording) receiveStatus = 'Enregistrement manuel';
  else if (scan?.paused) receiveStatus = 'En pause';
  else if (telemetry?.voice_detected && (!scan || scan.signal)) receiveStatus = 'Voix détectée';
  else if (scan?.signal) receiveStatus = 'Signal détecté';
  else if (scan) receiveStatus = 'Scan en cours';

  async function discoverDevices() {
    const found = await api.getHackRFDevices();
    setDevices(found);
    const selected = resolveHackRFSelection(found, serial);
    setSerial(selected?.serial ?? '');
    return { found, selected };
  }

  async function refresh() {
    try {
      const { found } = await discoverDevices();
      setError(found.length ? '' : 'Aucun HackRF One USB détecté. Activez le mode HackRF du PortaPack.');
    } catch (cause) {
      setError(String(cause));
    }
  }

  async function unlockAlerts() {
    try {
      alertAudio.current ??= new AudioContext();
      await alertAudio.current.resume();
      setAlertsReady(alertAudio.current.state === 'running');
    } catch {
      setAlertsReady(false);
    }
  }

  function stopListening() {
    const current = playback.current;
    playback.current = null;
    current?.socket.close();
    if (current) void current.context.close();
  }

  useEffect(() => {
    void refresh();
    return () => {
      stopListening();
      const context = alertAudio.current;
      alertAudio.current = null;
      if (context) void context.close();
    };
  }, []);

  useEffect(() => {
    const context = alertAudio.current;
    if (!alertsReady || !context || confirmation == null || lastAlert.current === confirmation) return;
    lastAlert.current = confirmation;
    const tone = context.createOscillator();
    const volume = context.createGain();
    const now = context.currentTime;
    tone.frequency.value = 880;
    volume.gain.setValueAtTime(0.08, now);
    volume.gain.exponentialRampToValueAtTime(0.001, now + 0.22);
    tone.connect(volume).connect(context.destination);
    tone.start(now);
    tone.stop(now + 0.23);
  }, [alertsReady, confirmation]);

  useEffect(() => {
    if (!receiving) {
      stopListening();
      setListening(false);
    }
  }, [receiving]);

  useEffect(() => {
    if (fixedFrequency == null) return;
    if (fixedReception) setReceiverMode('fixed');
    setMhz(String(fixedFrequency / 1e6));
  }, [fixedFrequency, fixedReception]);

  useEffect(() => {
    if (scanStart !== undefined && scanEnd !== undefined && scanStep !== undefined &&
        scanHang !== undefined && scanThreshold !== undefined) {
      setReceiverMode('scan');
      setStartMhz(String(scanStart / 1e6));
      setEndMhz(String(scanEnd / 1e6));
      setStepKhz(String(scanStep / 1e3));
      setHangMs(String(scanHang));
      setSignalDbfs(String(scanThreshold));
    }
  }, [scanStart, scanEnd, scanStep, scanHang, scanThreshold]);

  async function run(action: () => Promise<void>) {
    setBusy(true);
    setError('');
    try {
      await action();
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause));
    } finally {
      setBusy(false);
    }
  }

  function controlScan(action: HackRFScanAction) {
    void run(async () => {
      const update = await api.controlHackRFScan(action);
      if (action === 'stop' && update.applied_frequency_hz != null) {
        setReceiverMode('fixed');
        setMhz(String(update.applied_frequency_hz / 1e6));
        onTuned({ ...settings, frequency_hz: update.applied_frequency_hz }, update);
      } else {
        onUpdate(update);
      }
    });
  }

  function toggleListening() {
    if (playback.current) {
      stopListening();
      setListening(false);
      return;
    }
    let context: AudioContext | undefined;
    try {
      context = new AudioContext();
      const audioContext = context;
      void audioContext.resume().catch(cause => setError(String(cause)));
      const socket = new WebSocket(liveAudioUrl);
      socket.binaryType = 'arraybuffer';
      playback.current = { context: audioContext, socket };
      let nextTime = 0;
      socket.onmessage = ({ data }) => {
        if (playback.current?.socket !== socket || !data.byteLength) return;
        const now = audioContext.currentTime;
        if (nextTime > now + 0.25) return;
        const pcm = new Float32Array(data);
        const buffer = audioContext.createBuffer(1, pcm.length, 16000);
        buffer.copyToChannel(pcm, 0);
        const source = audioContext.createBufferSource();
        source.buffer = buffer;
        source.connect(audioContext.destination);
        nextTime = nextTime < now ? now + 0.06 : nextTime;
        source.start(nextTime);
        nextTime += buffer.duration;
      };
      socket.onclose = () => {
        if (playback.current?.socket !== socket) return;
        stopListening();
        setListening(false);
        setError('Le flux d’écoute a été interrompu.');
      };
      setListening(true);
    } catch (cause) {
      if (context) void context.close();
      setError(String(cause));
    }
  }

  function startReception() {
    if (recordMode === 'confirm') void unlockAlerts();
    void run(async () => {
      const { found, selected } = await discoverDevices();
      if (!selected) {
        throw new Error(found.length ? 'Sélectionnez un HackRF USB.' : 'Aucun HackRF USB disponible.');
      }
      if (displayMode === 'scan') {
        const start_hz = Math.round(Number(startMhz) * 1e6);
        const end_hz = Math.round(Number(endMhz) * 1e6);
        const step_hz = Math.round(Number(stepKhz) * 1e3);
        const update = await api.startHackRFScan({
          start_hz, end_hz, step_hz, hang_ms: Number(hangMs), signal_dbfs: Number(signalDbfs),
        }, selected.serial);
        onTuned(await api.getSettings(), update);
      } else {
        const updated: AppSettings = {
          ...settings, source: 'hackrf', hackrf_serial: selected.serial,
          frequency_hz: Math.round(Number(mhz) * 1e6), sample_rate: 16000,
          modulation: 'NFM', device_id: null, device_name: selected.label,
        };
        const update = await api.startMonitoring(updated);
        onTuned(await api.getSettings(), update);
      }
    });
  }

  function chooseRecordingMode(mode: HackRFRecordingMode) {
    if (mode === 'confirm') void unlockAlerts();
    void run(async () => onUpdate(await api.setHackRFRecordingMode(mode)));
  }

  function answer(accept: boolean) {
    if (confirmation != null) {
      void run(async () => onUpdate(await api.answerHackRFConfirmation(confirmation, accept)));
    }
  }

  const choice = (active: boolean) =>
    `rounded border px-3 py-2 text-xs ${active ? 'border-cyan-300 bg-cyan-300/10 text-cyan-200' : 'border-[#35383F] text-[#B7BAC2]'} disabled:opacity-50`;

  return (
    <div className="mt-4 space-y-4 text-xs text-[#E0E0E0]">
      <div className="grid grid-cols-2 gap-2" role="group" aria-label="Mode de réception NFM">
        <button type="button" className={choice(displayMode === 'fixed')} aria-pressed={displayMode === 'fixed'}
          disabled={busy || receiving} onClick={() => setReceiverMode('fixed')}>Fréquence fixe</button>
        <button type="button" className={choice(displayMode === 'scan')} aria-pressed={displayMode === 'scan'}
          disabled={busy || receiving} onClick={() => setReceiverMode('scan')}>Balayage</button>
      </div>
      <form className="space-y-3" onSubmit={event => {
        event.preventDefault();
        startReception();
      }}>
        <fieldset className="space-y-3" disabled={busy || receiving}>
          <div className="flex flex-wrap items-end gap-2">
            <label className="flex min-w-0 flex-1 flex-col gap-1">
              Périphérique HackRF USB
              <select className="w-full rounded border border-[#35383F] bg-[#151619] p-2" value={serial}
                onChange={event => setSerial(event.target.value)}>
                <option value="">{devices.length ? 'Sélectionner un appareil' : 'Aucun appareil'}</option>
                {devices.map(device => <option key={device.serial} value={device.serial}>{device.label}</option>)}
              </select>
            </label>
            <button type="button" className={choice(false)} onClick={() => void run(refresh)}>Actualiser</button>
          </div>
          <div className="grid grid-cols-2 gap-2">
            {(displayMode === 'fixed' ? ([
              ['Fréquence (MHz)', mhz, setMhz, 1, 6000, 0.000001],
            ] as const) : ([
              ['Début (MHz)', startMhz, setStartMhz, 1, 6000, 0.000001],
              ['Fin (MHz)', endMhz, setEndMhz, 1, 6000, 0.000001],
              ['Pas (kHz)', stepKhz, setStepKhz, 1, 5999000, 0.001],
              ['Temporisation (ms)', hangMs, setHangMs, 100, 10000, 1],
              ['Seuil RF (dBFS)', signalDbfs, setSignalDbfs, -100, 0, 0.1],
            ] as const)).map(([label, value, setValue, min, max, step]) => (
              <label key={label}>
                {label}
                <input className="mt-1 w-full rounded border border-[#35383F] bg-[#151619] p-2" type="number"
                  required min={min} max={max} step={step} value={value} onChange={event => setValue(event.target.value)} />
              </label>
            ))}
          </div>
        </fieldset>
        {receiving ? (
          <button type="button" className={choice(false)} disabled={busy} onClick={() => void run(onStop)}>Arrêter la réception</button>
        ) : (
          <button type="submit" className={choice(true)} disabled={busy}>Démarrer la réception NFM</button>
        )}
        {scan && (
          <div className="flex flex-wrap gap-2">
            <button type="button" className={choice(false)} disabled={busy || Boolean(telemetry?.manual_recording && scan.paused)}
              onClick={() => controlScan(scan.paused ? 'resume' : 'pause')}>{scan.paused ? 'Reprendre' : 'Pause'}</button>
            <button type="button" className={choice(false)} disabled={busy || telemetry?.manual_recording || confirmation != null}
              onClick={() => controlScan('next')}>Canal suivant</button>
            <button type="button" className={choice(true)} disabled={busy}
              onClick={() => controlScan('stop')}>Rester sur cette fréquence</button>
          </div>
        )}
      </form>
      <div className="space-y-2 border-t border-[#35383F] pt-3">
        <div className="flex flex-wrap gap-2" role="group" aria-label="Mode d’enregistrement">
          {([['auto', 'Automatique'], ['confirm', 'Sur confirmation'], ['manual', 'Manuel']] as const).map(([mode, label]) => (
            <button key={mode} type="button" className={choice(recordMode === mode)}
              aria-pressed={recordMode === mode} disabled={busy} onClick={() => chooseRecordingMode(mode)}>{label}</button>
          ))}
        </div>
        {recordMode === 'confirm' && !alertsReady && (
          <button type="button" className={choice(false)} onClick={() => void unlockAlerts()}>Activer le bip</button>
        )}
        {confirmation != null && (
          <div role="alert" className="rounded border border-amber-400/60 bg-amber-400/10 p-3">
            <p className="mb-2">Voix détectée. Enregistrer cette transmission ?</p>
            <div className="flex gap-2">
              <button type="button" className={choice(true)} disabled={busy || !recordReady} onClick={() => answer(true)}>Enregistrer</button>
              <button type="button" className={choice(false)} disabled={busy} onClick={() => answer(false)}>Ignorer</button>
            </div>
          </div>
        )}
        <div className="flex flex-wrap gap-2">
          <button type="button" className={choice(listening)} disabled={!applied} aria-pressed={listening} onClick={toggleListening}>
            {listening ? 'Muet' : 'Écouter en direct'}
          </button>
          {confirmation == null && (
            <button type="button" className={choice(false)} disabled={!recordReady || busy || telemetry?.manual_recording}
              onClick={() => void run(async () => onUpdate(await api.setManualRecording(true)))}>Enregistrer</button>
          )}
          <button type="button" className={choice(recording)} disabled={!recording || busy}
            onClick={() => void run(async () => onUpdate(await api.setManualRecording(false)))}>Arrêter l’enregistrement</button>
        </div>
      </div>
      <p role="status">{receiveStatus && `${receiveStatus} · `}{applied ? `Réception · ${applied / 1e6} MHz · NFM` : 'Aucune fréquence appliquée'}</p>
      {receiving && telemetry?.vad_backend === 'acoustic_fallback' && (
        <p role="status" className="text-amber-200">Détection vocale de secours active · Silero indisponible</p>
      )}
      {receiving && !recordReady && <p role="status">Attente d’un flux audio HackRF stable…</p>}
      {(error || telemetry?.recording_error) && <p role="alert" className="text-red-400">{error || telemetry?.recording_error}</p>}
    </div>
  );
}
