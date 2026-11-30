import { useEffect, useState } from 'react';
import { MonitorUpdate } from '../types';

interface Sample {
  time: number;
  level: number;
}

const HISTORY_SECONDS = 30;
const LEFT = 56;
const RIGHT = 588;
const TOP = 14;
const BOTTOM = 158;
const LEVEL_FLOOR = -120;

const y = (level: number) =>
  BOTTOM - (Math.min(0, Math.max(LEVEL_FLOOR, level)) - LEVEL_FLOOR) / -LEVEL_FLOOR * (BOTTOM - TOP);

function scale(value: number, low: number, high: number) {
  return LEFT + (value - low) / (high - low) * (RIGHT - LEFT);
}

export function HackRFMonitor({ telemetry }: { telemetry: MonitorUpdate | null }) {
  const [history, setHistory] = useState<Sample[]>([]);
  const scan = telemetry?.hackrf_scan;
  const frequency = telemetry?.applied_frequency_hz;
  const power = telemetry?.hackrf_rf_dbfs;
  const time = telemetry?.timestamp;

  useEffect(() => setHistory([]), [frequency, Boolean(scan)]);
  useEffect(() => {
    if (scan || frequency == null || power == null || time == null) return;
    setHistory(previous => previous.at(-1)?.time === time ? previous : [
      ...previous.filter(point => point.time >= time - HISTORY_SECONDS), { time, level: power },
    ]);
  }, [scan, frequency, power, time]);

  const recent = history.at(-1)?.time ?? 0;
  const readings = Object.entries(scan?.readings ?? {});
  const line = history.map(point =>
    `${scale(point.time, recent - HISTORY_SECONDS, recent)},${y(point.level)}`).join(' ');
  const ticks = scan ? [scan.start_hz, (scan.start_hz + scan.end_hz) / 2, scan.end_hz] : [-30, -15, 0];
  const indicators = [
    ['Porteuse', Boolean(scan?.signal ?? (power != null && power >= -48))],
    ['Voix', Boolean(telemetry?.voice_detected)],
    ['REC', Boolean(telemetry?.recording)],
  ] as const;

  return (
    <section aria-label="Mesures radio HackRF" className="space-y-3 rounded-lg border border-[#35383F] bg-[#101218] p-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h3 className="text-xs text-[#ADB3BF]">Puissance RF · dBFS</h3>
          <p className="font-mono text-lg text-cyan-200">
            {frequency != null ? `${frequency / 1e6} MHz` : '—'}
            {power != null && <span className="ml-3 text-sm text-[#ADB3BF]">{power.toFixed(1)} dBFS</span>}
          </p>
        </div>
        <div className="flex gap-2">
          {indicators.map(([label, active]) => (
            <span key={label} className={`rounded border px-2 py-1 text-xs ${active
              ? label === 'REC' ? 'border-red-400/70 text-red-300' : 'border-cyan-300/60 text-cyan-200'
              : 'border-[#35383F] text-[#ADB3BF]'}`}>
              {label} {active ? '●' : '○'}
            </span>
          ))}
        </div>
      </div>
      <svg viewBox="0 0 604 189" className="w-full font-mono" role="img"
        aria-label={scan ? 'Puissance RF des canaux mesurés' : 'Puissance RF sur les 30 dernières secondes'}>
        {[0, -30, -60, -90, -120].map(level => (
          <g key={level}>
            <line x1={LEFT} x2={RIGHT} y1={y(level)} y2={y(level)} stroke="#35383F" />
            <text x={LEFT - 8} y={y(level) + 4} textAnchor="end" fill="#ADB3BF" fontSize="11">{level}</text>
          </g>
        ))}
        {ticks.map((tick, index) => (
          <text key={tick} x={LEFT + index * (RIGHT - LEFT) / 2} y="181"
            textAnchor={index === 0 ? 'start' : index === 2 ? 'end' : 'middle'}
            fill="#ADB3BF" fontSize="11">{scan ? `${tick / 1e6} MHz` : `${tick} s`}</text>
        ))}
        {scan ? (
          <>
            <line x1={LEFT} x2={RIGHT} y1={y(scan.signal_dbfs)} y2={y(scan.signal_dbfs)}
              stroke="#FCD34D" strokeDasharray="5 4" />
            {readings.map(([hz, level]) => {
              const x = scale(Number(hz), scan.start_hz, scan.end_hz);
              return <line key={hz} x1={x} x2={x} y1={BOTTOM} y2={y(level)} stroke="#0891B2" strokeWidth="3">
                <title>{Number(hz) / 1e6} MHz · {level.toFixed(1)} dBFS</title>
              </line>;
            })}
            {frequency != null && frequency >= scan.start_hz && frequency <= scan.end_hz && (
              <line x1={scale(frequency, scan.start_hz, scan.end_hz)}
                x2={scale(frequency, scan.start_hz, scan.end_hz)} y1={TOP} y2={BOTTOM}
                stroke="#67E8F9" strokeWidth="2" />
            )}
          </>
        ) : (
          <polyline points={line} fill="none" stroke="#67E8F9" strokeWidth="2" />
        )}
      </svg>
      {scan && <p className="text-xs text-amber-200">Seuil RF · {scan.signal_dbfs} dBFS</p>}
    </section>
  );
}
