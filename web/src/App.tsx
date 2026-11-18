import { Navigate, Route, Routes } from 'react-router-dom';
import Layout from './components/Layout';
import HistoryPage from './pages/HistoryPage';
import NewCalcPage from './pages/NewCalcPage';
import ReportPage from './pages/ReportPage';

export default function App() {
  return (
    <Layout>
      <Routes>
        <Route path="/" element={<HistoryPage />} />
        <Route path="/new" element={<NewCalcPage />} />
        <Route path="/calc/:id" element={<ReportPage />} />
        {/* Неизвестные пути возвращаем на историю расчётов. */}
        <Route path="*" element={<Navigate to="/" replace />} />
      </Routes>
    </Layout>
  );
}
