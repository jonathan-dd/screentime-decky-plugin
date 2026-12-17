import { useCallback, useEffect, useState } from "react";
import {
    ButtonItem,
    PanelSection,
    PanelSectionRow,
    SliderField,
    TextField,
    ToggleField,
} from "@decky/ui";
import {
    addEventListener,
    definePlugin,
    removeEventListener,
    toaster,
    useQuickAccessVisible,
} from "@decky/api";
import { FaHourglassHalf } from "react-icons/fa";

import {
    changePin,
    getState,
    lock,
    removePin,
    setEnabled,
    setSettings,
    setupPin,
    unlock,
} from "./api";
import type { PluginState, SettingPatch, ToastMessage } from "./types";

function formatMinutes(seconds: number): string {
    const total = Math.max(0, Math.round(seconds / 60));
    const hours = Math.floor(total / 60);
    const minutes = total % 60;
    return hours > 0 ? `${hours} h ${minutes} min` : `${minutes} min`;
}

function formatClock(seconds: number): string {
    const total = Math.max(0, Math.ceil(seconds));
    const minutes = Math.floor(total / 60);
    const rest = total % 60;
    return `${minutes}:${String(rest).padStart(2, "0")}`;
}

function statusLine(state: PluginState): string {
    if (state.state === "locked") {
        return "Tageslimit erreicht – gesperrt bis 0:00";
    }
    if (state.state === "break") {
        return `Pause – noch ${formatClock(state.break_remaining_s)}`;
    }
    if (state.state === "playing") {
        return `Spiel läuft – noch ${formatClock(state.session_remaining_s)}`;
    }
    if (!state.enabled) {
        return "Plugin ist aus";
    }
    return "Kein Spiel aktiv";
}

const panelStyle: React.CSSProperties = {
    paddingBottom: "24px",
};

const statusStyle: React.CSSProperties = {
    fontWeight: 600,
    fontSize: "1.05em",
};

const subStyle: React.CSSProperties = {
    opacity: 0.75,
    fontSize: "0.9em",
};

const messageStyle: React.CSSProperties = {
    fontSize: "0.85em",
    color: "#ffb4a2",
};

const ScreenTimePanel = () => {
    const visible = useQuickAccessVisible();
    const [state, setState] = useState<PluginState | null>(null);
    const [loadError, setLoadError] = useState(false);
    const [pinInput, setPinInput] = useState("");
    const [newPin, setNewPin] = useState("");
    const [message, setMessage] = useState("");

    const refresh = useCallback(async () => {
        try {
            setState(await getState());
            setLoadError(false);
        } catch {
            // Backend startet evtl. gerade — der nächste Poll versucht es erneut.
            setLoadError(true);
        }
    }, []);

    useEffect(() => {
        void refresh();
    }, [visible, refresh]);

    useEffect(() => {
        if (!visible) {
            return;
        }
        const timer = window.setInterval(() => {
            void refresh();
        }, 1000);
        return () => {
            window.clearInterval(timer);
        };
    }, [visible, refresh]);

    const applySetting = useCallback(
        async (patch: SettingPatch) => {
            if (!state) {
                return;
            }
            setState({ ...state, ...patch });
            const ok = await setSettings(patch);
            setMessage(ok ? "" : "PIN erforderlich.");
            void refresh();
        },
        [state, refresh],
    );

    const onToggle = useCallback(
        async (enabled: boolean) => {
            if (!state) {
                return;
            }
            setState({ ...state, enabled });
            const ok = await setEnabled(enabled);
            setMessage(ok ? "" : "PIN erforderlich.");
            if (!ok) {
                void refresh();
            }
        },
        [state, refresh],
    );

    if (!state) {
        return (
            <PanelSection title="ScreenTime">
                <PanelSectionRow>
                    <div style={subStyle}>
                        {loadError
                            ? "Backend antwortet nicht — Plugin-Log in Decky prüfen."
                            : "Lade Status …"}
                    </div>
                </PanelSectionRow>
            </PanelSection>
        );
    }

    const locked = state.pin_set && !state.unlocked;
    const pausedSession = state.session_s > 0 && state.state === "idle";

    return (
        <div style={panelStyle}>
            <PanelSection title="Status">
                <PanelSectionRow>
                    <div style={statusStyle}>{statusLine(state)}</div>
                </PanelSectionRow>
                <PanelSectionRow>
                    <div style={subStyle}>
                        Heute: {formatMinutes(state.played_today_s)} / {state.daily_limit_min} min
                        {pausedSession
                            ? ` · Session pausiert, noch ${formatClock(state.session_remaining_s)}`
                            : ""}
                    </div>
                </PanelSectionRow>
                {state.state === "locked" ? (
                    <PanelSectionRow>
                        <div style={subStyle}>
                            Entsperrt wieder um Mitternacht (in {formatClock(state.seconds_until_midnight)}).
                        </div>
                    </PanelSectionRow>
                ) : null}
                {state.suspend_error ? (
                    <PanelSectionRow>
                        <div style={messageStyle}>Suspend-Fehler: {state.suspend_error}</div>
                    </PanelSectionRow>
                ) : null}
            </PanelSection>

            <PanelSection title="Einstellungen">
                <PanelSectionRow>
                    <ToggleField
                        label="Plugin aktiv"
                        description={locked ? "PIN erforderlich" : "Limits und Pausen durchsetzen"}
                        checked={state.enabled}
                        disabled={locked}
                        onChange={(value: boolean) => void onToggle(value)}
                    />
                </PanelSectionRow>
                <PanelSectionRow>
                    <SliderField
                        label="Tageslimit"
                        value={state.daily_limit_min}
                        min={30}
                        max={480}
                        step={15}
                        disabled={locked}
                        showValue
                        valueSuffix=" min"
                        onChange={(value: number) => void applySetting({ daily_limit_min: value })}
                    />
                </PanelSectionRow>
                <PanelSectionRow>
                    <SliderField
                        label="Spielzeit am Stück"
                        value={state.session_min}
                        min={5}
                        max={120}
                        step={5}
                        disabled={locked}
                        showValue
                        valueSuffix=" min"
                        onChange={(value: number) => void applySetting({ session_min: value })}
                    />
                </PanelSectionRow>
                <PanelSectionRow>
                    <SliderField
                        label="Pause"
                        value={state.break_min}
                        min={5}
                        max={60}
                        step={5}
                        disabled={locked}
                        showValue
                        valueSuffix=" min"
                        onChange={(value: number) => void applySetting({ break_min: value })}
                    />
                </PanelSectionRow>
                <PanelSectionRow>
                    <SliderField
                        label="Vorwarnung"
                        value={state.warn_sec}
                        min={15}
                        max={300}
                        step={15}
                        disabled={locked}
                        showValue
                        valueSuffix=" s"
                        onChange={(value: number) => void applySetting({ warn_sec: value })}
                    />
                </PanelSectionRow>
            </PanelSection>

            <PanelSection title="PIN-Schutz">
                {!state.pin_set ? (
                    <>
                        <PanelSectionRow>
                            <div style={subStyle}>
                                Optional: 4–6 Ziffern. Sperrt Einstellungen und den Aktiv-Schalter.
                            </div>
                        </PanelSectionRow>
                        <PanelSectionRow>
                            <TextField
                                label="Neue PIN"
                                bIsPassword
                                rangeMin={4}
                                rangeMax={6}
                                mustBeNumeric
                                value={pinInput}
                                onChange={(event) => setPinInput(event.target.value)}
                            />
                        </PanelSectionRow>
                        <PanelSectionRow>
                            <ButtonItem
                                layout="below"
                                onClick={async () => {
                                    const ok = await setupPin(pinInput);
                                    setMessage(ok ? "" : "PIN muss aus 4–6 Ziffern bestehen.");
                                    setPinInput("");
                                    void refresh();
                                }}
                            >
                                PIN-Schutz aktivieren
                            </ButtonItem>
                        </PanelSectionRow>
                    </>
                ) : null}

                {state.pin_set && !state.unlocked ? (
                    <>
                        <PanelSectionRow>
                            <div style={subStyle}>
                                Geschützt
                                {state.lockout_remaining_s > 0
                                    ? ` – gesperrt für ${Math.ceil(state.lockout_remaining_s)} s`
                                    : ""}
                            </div>
                        </PanelSectionRow>
                        <PanelSectionRow>
                            <TextField
                                label="PIN"
                                bIsPassword
                                rangeMin={4}
                                rangeMax={6}
                                mustBeNumeric
                                value={pinInput}
                                onChange={(event) => setPinInput(event.target.value)}
                            />
                        </PanelSectionRow>
                        <PanelSectionRow>
                            <ButtonItem
                                layout="below"
                                onClick={async () => {
                                    const ok = await unlock(pinInput);
                                    setMessage(ok ? "" : "Falsche PIN.");
                                    setPinInput("");
                                    void refresh();
                                }}
                            >
                                Entsperren
                            </ButtonItem>
                        </PanelSectionRow>
                    </>
                ) : null}

                {state.pin_set && state.unlocked ? (
                    <>
                        <PanelSectionRow>
                            <TextField
                                label="Neue PIN (4–6 Ziffern)"
                                bIsPassword
                                rangeMin={4}
                                rangeMax={6}
                                mustBeNumeric
                                value={newPin}
                                onChange={(event) => setNewPin(event.target.value)}
                            />
                        </PanelSectionRow>
                        <PanelSectionRow>
                            <ButtonItem
                                layout="below"
                                onClick={async () => {
                                    const ok = await changePin(newPin);
                                    setMessage(ok ? "" : "PIN muss aus 4–6 Ziffern bestehen.");
                                    setNewPin("");
                                    void refresh();
                                }}
                            >
                                PIN ändern
                            </ButtonItem>
                        </PanelSectionRow>
                        <PanelSectionRow>
                            <ButtonItem
                                layout="below"
                                onClick={async () => {
                                    const ok = await removePin();
                                    setMessage(ok ? "" : "PIN konnte nicht entfernt werden.");
                                    void refresh();
                                }}
                            >
                                PIN-Schutz entfernen
                            </ButtonItem>
                        </PanelSectionRow>
                        <PanelSectionRow>
                            <ButtonItem
                                layout="below"
                                onClick={async () => {
                                    await lock();
                                    setMessage("");
                                    void refresh();
                                }}
                            >
                                Jetzt sperren
                            </ButtonItem>
                        </PanelSectionRow>
                    </>
                ) : null}

                {message ? (
                    <PanelSectionRow>
                        <div style={messageStyle}>{message}</div>
                    </PanelSectionRow>
                ) : null}
            </PanelSection>
        </div>
    );
};

export default definePlugin(() => {
    const onToast = (message: ToastMessage) => {
        if (!message || typeof message.body !== "string") {
            return;
        }
        toaster.toast({
            title: message.title || "ScreenTime",
            body: message.body,
        });
    };
    const listener = addEventListener<[ToastMessage]>("screentime:toast", onToast);

    return {
        name: "ScreenTime",
        titleView: <div>ScreenTime</div>,
        content: <ScreenTimePanel />,
        icon: <FaHourglassHalf />,
        onDismount() {
            removeEventListener("screentime:toast", listener);
        },
    };
});
