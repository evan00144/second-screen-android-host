package io.github.evan00144.extendo;

/** Handshake feature names (docs/linux-0.24-spec.md §3). */
final class Features {
    static final String INPUT = "input";
    static final String INPUT_STATE = "input-state";
    static final String REPORT = "report";
    static final String KEYFRAME_REQUEST = "keyframe-request";

    static final String[] CLIENT = {INPUT, INPUT_STATE, REPORT, KEYFRAME_REQUEST};

    private Features() {
    }
}
