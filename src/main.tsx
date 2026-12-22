import { createRoot } from 'react-dom/client';
import App from './App.tsx';
import MiniApp from './miniapp/MiniApp.tsx';
import './index.css';

function shouldMountMiniApp(): boolean {
  if (typeof window === 'undefined') return false;
  const pathname = window.location.pathname || '';
  if (pathname === '/webapp' || pathname.startsWith('/webapp/')) return true;
  const mode = new URLSearchParams(window.location.search).get('mode');
  return mode === 'webapp';
}

createRoot(document.getElementById('root')!).render(
  shouldMountMiniApp() ? <MiniApp /> : <App />
);

