import React, { createContext, useCallback, useContext, useEffect, useMemo, useState } from 'react';

import { setApiConfig, setUnauthorizedHandler, normalizeBaseUrl } from '@/api/client';
import { checkAuth, checkHealth } from '@/api/system';
import { clearToken, loadSettings, saveSettings } from './settings';

type SessionState = 'loading' | 'setup' | 'ready';

interface SessionValue {
  state: SessionState;
  baseUrl: string;
  /** Verifies /health then an authenticated call; persists only on success. */
  connect: (baseUrl: string, token: string) => Promise<void>;
  disconnect: () => Promise<void>;
}

const SessionContext = createContext<SessionValue | null>(null);

export function SessionProvider({ children }: { children: React.ReactNode }) {
  const [state, setState] = useState<SessionState>('loading');
  const [baseUrl, setBaseUrl] = useState('');

  const disconnect = useCallback(async () => {
    setApiConfig(null);
    await clearToken();
    setState('setup');
  }, []);

  useEffect(() => {
    let active = true;
    loadSettings()
      .then((settings) => {
        if (!active) return;
        if (settings) {
          setApiConfig(settings);
          setBaseUrl(settings.baseUrl);
          setState('ready');
        } else {
          setState('setup');
        }
      })
      .catch(() => active && setState('setup'));
    return () => {
      active = false;
    };
  }, []);

  useEffect(() => {
    setUnauthorizedHandler(() => {
      void disconnect();
    });
    return () => setUnauthorizedHandler(null);
  }, [disconnect]);

  const connect = useCallback(async (rawUrl: string, token: string) => {
    const config = { baseUrl: normalizeBaseUrl(rawUrl), token: token.trim() };
    await checkHealth(config);
    await checkAuth(config);
    await saveSettings({ baseUrl: config.baseUrl, token: config.token });
    setApiConfig(config);
    setBaseUrl(config.baseUrl);
    setState('ready');
  }, []);

  const value = useMemo(() => ({ state, baseUrl, connect, disconnect }), [state, baseUrl, connect, disconnect]);
  return <SessionContext.Provider value={value}>{children}</SessionContext.Provider>;
}

export function useSession(): SessionValue {
  const value = useContext(SessionContext);
  if (!value) throw new Error('SessionProvider missing');
  return value;
}
