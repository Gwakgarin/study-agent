import { useEffect } from "react";
import { BrowserRouter, Routes, Route, useLocation } from "react-router-dom";
import { trackPage } from "./analytics";
import Landing from "./pages/Landing";
import Projects from "./pages/Projects";
import ChatApp from "./pages/ChatApp";
import Login from "./pages/Login";
import RequireAuth from "./components/RequireAuth";

function PageViews() {
  const { pathname } = useLocation();
  useEffect(() => {
    trackPage(pathname);
  }, [pathname]);
  return null;
}

export default function App() {
  return (
    <BrowserRouter>
      <PageViews />
      <Routes>
        <Route path="/" element={<Landing />} />
        <Route path="/login" element={<Login />} />
        <Route path="/app" element={<RequireAuth><Projects /></RequireAuth>} />
        <Route path="/app/:projectId" element={<RequireAuth><ChatApp /></RequireAuth>} />
      </Routes>
    </BrowserRouter>
  );
}
