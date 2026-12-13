import { createContext, useContext, useEffect, useState, type ReactNode } from "react";
import { Navigate, useLocation } from "react-router-dom";
import { fetchMe, startGuest } from "../api";
import SaveProgress from "./SaveProgress";
import type { ApiError } from "../api";
import type { User } from "../types";

interface UserContextValue {
  user: User;
  openSave: () => void;
}

type AuthState =
  | { status: "loading"; user: null; notice: null }
  | { status: "in"; user: User }
  | { status: "out"; user: null; notice: string };

// Only read below <RequireAuth>, which always provides a value.
const UserContext = createContext<UserContextValue>(null!);

export function useUser() {
  return useContext(UserContext).user;
}

// Lets any screen open the "save progress" dialog, e.g. when a guest tries to upload.
export function useSaveProgress() {
  return useContext(UserContext).openSave;
}

export default function RequireAuth({ children }: { children: ReactNode }) {
  const location = useLocation();
  const [state, setState] = useState<AuthState>({ status: "loading", user: null, notice: null });
  const [saveOpen, setSaveOpen] = useState(false);

  useEffect(() => {
    // No login yet: start as a guest so the app can be tried without signing up.
    fetchMe()
      .catch(() => startGuest())
      .then((user) => setState({ status: "in", user }))
      // Explain on the login page why the guest start failed: the daily limit says so itself,
      // anything else (server error, blocked cookies, offline) gets a general line.
      .catch((err: ApiError) =>
        setState({
          status: "out",
          user: null,
          notice: err.status === 429 ? err.message : "둘러보기를 시작하지 못했어요. 잠시 후 다시 시도하거나 가입해서 이어 주세요.",
        }),
      );
  }, []);

  if (state.status === "loading") return null;
  if (state.status === "out") {
    return <Navigate to="/login" replace state={{ from: location.pathname, notice: state.notice }} />;
  }

  const value: UserContextValue = { user: state.user, openSave: () => setSaveOpen(true) };
  return (
    <UserContext.Provider value={value}>
      {state.user.is_guest && <GuestBar onSave={value.openSave} />}
      {children}
      {saveOpen && (
        <SaveProgress
          onClose={() => setSaveOpen(false)}
          onSaved={(user) => {
            setState({ status: "in", user });
            setSaveOpen(false);
          }}
        />
      )}
    </UserContext.Provider>
  );
}

function GuestBar({ onSave }: { onSave: () => void }) {
  return (
    <div className="guest-bar" role="status">
      <span>게스트로 둘러보는 중이에요. 기록을 저장하면 다른 기기에서도 이어서 복습할 수 있어요.</span>
      <button type="button" onClick={onSave}>
        기록 저장하기
      </button>
    </div>
  );
}
