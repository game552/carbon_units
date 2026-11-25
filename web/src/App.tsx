import { Navigate, Route, Routes } from 'react-router-dom';
import WorkspacePage from './pages/WorkspacePage';

export default function App() {
  return (
    <Routes>
      {/* Карта — основной экран; история и форма живут в плавающих панелях. */}
      <Route path="/" element={<WorkspacePage />} />
      {/* Прямая ссылка на форму: открываем рабочий стол с вкладкой «Новый расчёт». */}
      <Route path="/new" element={<Navigate to="/?new=1" replace />} />
      <Route path="/calc/:id" element={<WorkspacePage />} />
      {/* Неизвестные пути возвращаем на рабочий стол. */}
      <Route path="*" element={<Navigate to="/" replace />} />
    </Routes>
  );
}
