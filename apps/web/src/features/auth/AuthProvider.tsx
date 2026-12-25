import {
  createContext,
  useContext,
  useEffect,
  useRef,
  useState,
  type ReactNode,
} from "react";
import type { User } from "../../types/auth";
import { getProfile, signIn, signOut } from "../../services/auth";
import { registerUnauthorized, setCsrfToken } from "../../services/api";

interface AuthState {
  user: User | null;
  notice: string;
  isRestoring: boolean;
  login: (email: string, password: string) => Promise<void>;
  logout: () => Promise<void>;
  updateCurrentRoles: (roles: User["roles"]) => void;
}

const AuthContext = createContext<AuthState | null>(null);
const sessionHintKey = "aegiscore.auth.active";

function setSessionHint(value: boolean) {
  try {
    if (value) window.sessionStorage.setItem(sessionHintKey, "1");
    else window.sessionStorage.removeItem(sessionHintKey);
  } catch {
    // The HttpOnly cookie remains authoritative if browser storage is disabled.
  }
}

export function AuthProvider({ children }: { children: ReactNode }) {
  const [user, setUser] = useState<User | null>(null);
  const [notice, setNotice] = useState("");
  const [isRestoring, setIsRestoring] = useState(true);
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const hasSession = useRef(false);

  const clear = () => {
    setCsrfToken(null);
    hasSession.current = false;
    setSessionHint(false);
    setUser(null);
    if (timer.current) clearTimeout(timer.current);
    timer.current = null;
  };

  const scheduleExpiry = (expiresIn: number) => {
    if (timer.current) clearTimeout(timer.current);
    timer.current = setTimeout(() => {
      clear();
      setNotice("Your session has expired. Please sign in again.");
    }, expiresIn * 1000);
  };

  useEffect(() => {
    let cancelled = false;
    const unregister = registerUnauthorized(() => {
      if (!hasSession.current) return;
      clear();
      setNotice("Your session has ended. Please sign in again.");
      setIsRestoring(false);
    });
    void getProfile()
      .then((profile) => {
        if (cancelled) return;
        setCsrfToken(profile.csrfToken);
        setSessionHint(true);
        setUser(profile.user);
        hasSession.current = true;
        scheduleExpiry(profile.expiresIn);
        setNotice("");
      })
      .catch(() => {
        if (cancelled) return;
        clear();
      })
      .finally(() => {
        if (!cancelled) setIsRestoring(false);
      });
    return () => {
      cancelled = true;
      unregister();
      setCsrfToken(null);
      if (timer.current) clearTimeout(timer.current);
      timer.current = null;
    };
  }, []);

  async function login(email: string, password: string) {
    clear();
    const result = await signIn(email, password);
    setCsrfToken(result.csrfToken);
    setSessionHint(true);
    try {
      const profile = await getProfile();
      setCsrfToken(profile.csrfToken);
      setUser(profile.user);
      hasSession.current = true;
      setNotice("");
      scheduleExpiry(result.expiresIn);
    } catch (error) {
      clear();
      throw error;
    }
  }

  async function logout() {
    await signOut();
    clear();
    setNotice("You have signed out securely.");
  }

  const updateCurrentRoles = (roles: User["roles"]) => {
    setUser((current) => (current ? { ...current, roles } : current));
  };

  return (
    <AuthContext.Provider
      value={{ user, notice, isRestoring, login, logout, updateCurrentRoles }}
    >
      {children}
    </AuthContext.Provider>
  );
}

export function useAuth() {
  const value = useContext(AuthContext);
  if (!value) throw new Error("AuthProvider is required");
  return value;
}
