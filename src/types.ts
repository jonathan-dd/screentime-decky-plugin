export type PluginRunState = "idle" | "playing" | "break" | "locked";

export interface PluginState {
    enabled: boolean;
    state: PluginRunState;
    game_running: boolean;
    game_appid: string;
    played_today_s: number;
    daily_limit_s: number;
    session_s: number;
    session_min: number;
    break_min: number;
    daily_limit_min: number;
    warn_sec: number;
    session_remaining_s: number;
    break_remaining_s: number;
    seconds_until_midnight: number;
    today: string;
    pin_set: boolean;
    unlocked: boolean;
    lockout_remaining_s: number;
    suspend_in_flight: boolean;
    suspend_error: string;
    rtc_wake_supported: boolean;
}

export interface SettingPatch {
    daily_limit_min?: number;
    session_min?: number;
    break_min?: number;
    warn_sec?: number;
}

export interface ToastMessage {
    title?: string;
    body?: string;
}
