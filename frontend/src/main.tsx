import { createRoot } from 'react-dom/client';
import { useState } from 'react';
import { Collection } from './Collection';
import { Reports } from './Reports';
import './styles.css';

function App() {
  const [tab, setTab] = useState<'reports' | 'collection'>('reports');

  return <main className="shell">
    <header className="app-header">
      <div><strong>CardBI</strong><span>交易数据分析</span></div>
    </header>
    <nav className="navigation" aria-label="工作区">
      <button aria-pressed={tab === 'reports'} onClick={() => setTab('reports')}>交易报告</button>
      <button aria-pressed={tab === 'collection'} onClick={() => setTab('collection')}>数据采集</button>
    </nav>
    <div>
      <div hidden={tab !== 'reports'}><Reports /></div>
      <div hidden={tab !== 'collection'}><Collection active={tab === 'collection'} /></div>
    </div>
  </main>;
}

createRoot(document.getElementById('root')!).render(<App />);
