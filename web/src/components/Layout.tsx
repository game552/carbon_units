import type { ReactNode } from 'react';
import { NavLink } from 'react-router-dom';
import { LeafMark } from './ui';

export default function Layout({ children }: { children: ReactNode }) {
  return (
    <div className="app">
      <aside className="sidebar">
        <div className="brand">
          <span className="brand-mark"><LeafMark /></span>
          <span>
            <span className="brand-title">Carbon Units</span>
            <span className="brand-sub">потенциальные единицы</span>
          </span>
        </div>

        <nav className="nav">
          <NavLink to="/" end className={({ isActive }) => (isActive ? 'active' : '')}>
            <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8">
              <path d="M3 12a9 9 0 1 0 3-6.7" strokeLinecap="round" />
              <path d="M3 4v5h5" strokeLinecap="round" strokeLinejoin="round" />
              <path d="M12 8v4l3 2" strokeLinecap="round" />
            </svg>
            История расчётов
          </NavLink>
          <NavLink to="/new" className={({ isActive }) => (isActive ? 'active' : '')}>
            <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8">
              <path d="M12 5v14M5 12h14" strokeLinecap="round" />
            </svg>
            Новый расчёт
          </NavLink>
        </nav>

        <div className="side-foot">
          API :8000 · SQLite
          <br />
          Контракт отчёта v1.2
        </div>
      </aside>

      <main className="main">{children}</main>
    </div>
  );
}
