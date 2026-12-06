import { useSyncExternalStore } from 'react';
import { Check, Monitor, Moon, Sun } from 'lucide-react';

export type ThemeMode = 'system' | 'light' | 'dark';
export const ACCENTS = [
  { id: 'graphite', name: '石墨', light: '#18181b', dark: '#e7e7ea' },
  { id: 'indigo', name: '靛蓝', light: '#4f46e5', dark: '#8b8ff8' },
  { id: 'violet', name: '紫罗兰', light: '#6554cf', dark: '#a395f5' },
  { id: 'blue', name: '湖蓝', light: '#2563eb', dark: '#60a5fa' },
  { id: 'teal', name: '青碧', light: '#0f766e', dark: '#2dd4bf' },
  { id: 'green', name: '森绿', light: '#15803d', dark: '#4ade80' },
  { id: 'amber', name: '琥珀', light: '#b45309', dark: '#fbbf24' },
  { id: 'rose', name: '玫红', light: '#e11d48', dark: '#fb7185' },
] as const;
const MODES: { id: ThemeMode; name: string; desc: string; icon: typeof Sun }[] = [
  { id: 'light', name: '浅色', desc: '明亮纸感界面', icon: Sun },
  { id: 'dark', name: '深色', desc: '低眩光暗色界面', icon: Moon },
  { id: 'system', name: '跟随系统', desc: '随系统深浅自动切换', icon: Monitor },
];

type Pref = { mode: ThemeMode; accent: string };
type Snapshot = Pref & { resolved: 'light' | 'dark' };
const KEY = 'study-theme-v1';
const media = window.matchMedia('(prefers-color-scheme: dark)');

function decode(raw: string | null): Pref {
  try {
    const v = JSON.parse(raw || '{}');
    return {
      mode: v && ['light', 'dark', 'system'].includes(v.mode) ? v.mode : 'system',
      accent: v && ACCENTS.some(a => a.id === v.accent) ? v.accent : 'graphite',
    };
  } catch { return { mode: 'system', accent: 'graphite' }; }
}

let pref: Pref = (() => { try { return decode(localStorage.getItem(KEY)); } catch { return decode(null); } })();
let snapshot: Snapshot = { ...pref, resolved: 'light' };
const listeners = new Set<() => void>();

function apply() {
  const resolved = pref.mode === 'system' ? (media.matches ? 'dark' : 'light') : pref.mode;
  const root = document.documentElement;
  root.dataset.theme = resolved;
  root.dataset.accent = pref.accent;
  document.querySelector('meta[name="theme-color"]')?.setAttribute('content', resolved === 'dark' ? '#0f0f11' : '#f7f7f8');
  snapshot = { ...pref, resolved };
  listeners.forEach(fn => fn());
}
function update(next: Partial<Pref>) {
  pref = { ...pref, ...next };
  try { localStorage.setItem(KEY, JSON.stringify(pref)); } catch { /* Still applies for this session. */ }
  apply();
}
apply();
media.addEventListener('change', () => { if (pref.mode === 'system') apply(); });
window.addEventListener('storage', e => { if (e.key === KEY || e.key === null) { pref = decode(e.newValue); apply(); } });

const subscribe = (fn: () => void) => { listeners.add(fn); return () => { listeners.delete(fn); }; };
export function useTheme() { return useSyncExternalStore(subscribe, () => snapshot); }

export function ThemeSettings() {
  const theme = useTheme();
  return <div className="settings-appearance">
    <section className="appearance-group">
      <h3>外观模式</h3>
      <p>选择界面深浅模式；手写画布纸面始终保持浅色以保证笔迹与识图清晰。</p>
      <div className="appearance-modes">
        {MODES.map(m => <button key={m.id} type="button" aria-pressed={theme.mode === m.id} onClick={() => update({ mode: m.id })}>
          <m.icon size={18} />
          <strong>{m.name}</strong>
          <span>{m.desc}</span>
        </button>)}
      </div>
    </section>
    <section className="appearance-group">
      <h3>主色调</h3>
      <p>自定义按钮、选中态与进度条强调色，立即生效并保存在本机。</p>
      <div className="appearance-accents">
        {ACCENTS.map(a => {
          const color = theme.resolved === 'dark' ? a.dark : a.light;
          const active = theme.accent === a.id;
          return <button key={a.id} type="button" aria-label={`主色：${a.name}`} aria-pressed={active} onClick={() => update({ accent: a.id })}>
            <span className="swatch-dot" style={{ background: color }}>{active && <Check size={12} color={theme.resolved === 'dark' ? '#111' : '#fff'} />}</span>
            <span>{a.name}</span>
          </button>;
        })}
      </div>
    </section>
  </div>;
}
