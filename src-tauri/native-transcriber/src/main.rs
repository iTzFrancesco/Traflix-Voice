//! Private sidecar protocol: JSON header, then `samples` little-endian f32s.
//! Audio stays in pipes; stdout contains JSON replies only.
use serde::Deserialize;
use serde_json::json;
use std::io::{self, BufRead, Read, Write};
use transcribe_cpp::{
    Backend, Capabilities, DeviceType, Feature, Itn, Model, ModelOptions, Pnc, RunOptions,
    SessionOptions, TimestampKind,
};

const MAX_SAMPLES: usize = 16_000 * 600;

#[derive(Deserialize)]
#[serde(tag = "command", rename_all = "snake_case")]
enum Command {
    Init {
        model: String,
        #[serde(default)]
        cpu_only: bool,
    },
    Transcribe {
        samples: usize,
        /// Manual file transcriptions opt out of the latency shortcuts.
        #[serde(default)]
        quality: bool,
        #[serde(default)]
        language: Option<String>,
    },
    Probe,
    Quit,
}

fn read_audio(input: &mut impl Read, samples: usize) -> Result<Vec<f32>, String> {
    if samples == 0 || samples > MAX_SAMPLES {
        return Err("audio length outside supported range".into());
    }
    let mut bytes = vec![0; samples * 4];
    input
        .read_exact(&mut bytes)
        .map_err(|_| "incomplete audio frame")?;
    let audio: Vec<_> = bytes
        .as_chunks::<4>()
        .0
        .iter()
        .map(|b| f32::from_le_bytes(*b))
        .collect();
    if audio.iter().any(|s| !s.is_finite() || s.abs() > 1.0) {
        return Err("invalid PCM samples".into());
    }
    Ok(audio)
}

fn run(
    model: &Model,
    samples: &[f32],
    quality: bool,
    language: Option<&str>,
) -> Result<String, String> {
    let device = model.device().map_err(|e| e.to_string())?;
    // Hex limits CPU decoder workers on GPU to avoid spin-wait contention.
    let options = match device.device_type {
        DeviceType::Gpu | DeviceType::Igpu => SessionOptions {
            n_threads: 1,
            ..Default::default()
        },
        _ => SessionOptions::default(),
    };
    let capabilities = model.capabilities().map_err(|e| e.to_string())?;
    let limit = usize::try_from(capabilities.max_audio_ms)
        .ok()
        .filter(|ms| *ms > 0)
        .and_then(|ms| ms.checked_mul(16))
        .unwrap_or(samples.len());
    let run_options = decode_options(model, &capabilities, quality, language);
    let mut texts = Vec::new();
    for part in samples.chunks(limit.max(1)) {
        // Drop scratch after each run; retain only the model weights.
        let mut session = model.session_with(&options).map_err(|e| e.to_string())?;
        let transcript = session.run(part, &run_options).map_err(|e| e.to_string())?;
        texts.push(transcript.text.trim().to_owned());
    }
    Ok(texts.join(" ").trim().to_owned())
}

/// Latency-oriented settings for dictation; accuracy-oriented settings for files.
///
/// A dictation must answer within a second, so the family default (speculative
/// decoding) stays. A manually transcribed file can wait: speculative drafts are
/// disabled and the model returns punctuation, number formatting and the hinted
/// language instead of its most aggressive guesses.
fn decode_options(
    model: &Model,
    capabilities: &Capabilities,
    quality: bool,
    language: Option<&str>,
) -> RunOptions {
    let mut options = RunOptions {
        timestamps: TimestampKind::None,
        ..Default::default()
    };
    if !quality {
        return options;
    }
    if capabilities.supports_spec_decode {
        options.spec_k_drafts = 0;
    }
    if model.supports(Feature::Pnc) {
        options.pnc = Pnc::On;
    }
    if model.supports(Feature::Itn) {
        options.itn = Itn::On;
    }
    if let Some(code) = language.filter(|code| !code.is_empty()) {
        // An unsupported hint is worse than autodetect: it forces the wrong
        // language into the decoder instead of letting the model decide.
        if capabilities
            .languages
            .iter()
            .any(|known| known.eq_ignore_ascii_case(code))
        {
            options.language = Some(code.to_owned());
        }
    }
    options
}

fn main() {
    transcribe_cpp::disable_logging();
    let mut input = io::stdin().lock();
    let mut output = io::stdout().lock();
    let mut model = None;
    loop {
        let mut line = String::new();
        match input.read_line(&mut line) {
            Ok(0) | Err(_) => break,
            _ => {}
        }
        let result: Result<serde_json::Value, String> = (|| {
            match serde_json::from_str::<Command>(&line).map_err(|_| "invalid command")? {
                Command::Probe => {
                    let directory = std::env::current_exe()
                        .map_err(|e| e.to_string())?
                        .parent()
                        .ok_or("helper directory missing")?
                        .to_owned();
                    transcribe_cpp::init_backends(&directory).map_err(|e| e.to_string())?;
                    let gpu = transcribe_cpp::devices()
                        .iter()
                        .any(|d| matches!(d.device_type, DeviceType::Gpu | DeviceType::Igpu));
                    Ok(json!({"status":"probe", "gpu_available":gpu}))
                }
                Command::Quit => Ok(json!({"status":"bye"})),
                Command::Init {
                    model: path,
                    cpu_only,
                } => {
                    model = None;
                    let directory = std::env::current_exe()
                        .map_err(|e| e.to_string())?
                        .parent()
                        .ok_or("helper directory missing")?
                        .to_owned();
                    transcribe_cpp::init_backends_with(
                        Some(&directory),
                        if cpu_only {
                            transcribe_cpp::BackendMask::for_backend(Backend::Cpu)
                        } else {
                            transcribe_cpp::BackendMask::ALL
                        },
                    )
                    .map_err(|e| e.to_string())?;
                    let loaded = Model::load_with(
                        path,
                        &ModelOptions {
                            backend: if cpu_only {
                                Backend::Cpu
                            } else {
                                Backend::Auto
                            },
                            ..Default::default()
                        },
                    )
                    .map_err(|e| e.to_string())?;
                    if loaded.arch() != "parakeet" || loaded.variant() != "tdt-0.6b-ultra" {
                        return Err("expected Parakeet Ultra".into());
                    }
                    // As in Hex, complete a real inference before announcing readiness.
                    run(&loaded, &vec![0.0; 24_000], false, None)?;
                    let device = loaded.device().map_err(|e| e.to_string())?;
                    let reply = json!({"status":"ready", "backend":device.kind, "device":device.description});
                    model = Some(loaded);
                    Ok(reply)
                }
                Command::Transcribe {
                    samples,
                    quality,
                    language,
                } => {
                    let mut audio = read_audio(&mut input, samples)?;
                    audio.resize(audio.len().max(24_000), 0.0);
                    let loaded = model.as_ref().ok_or("model not loaded")?;
                    Ok(
                        json!({"status":"result", "text":run(loaded, &audio, quality, language.as_deref())?}),
                    )
                }
            }
        })();
        let fatal = result.is_err();
        let reply = result.unwrap_or_else(|message| json!({"status":"error", "message":message}));
        if serde_json::to_writer(&mut output, &reply).is_err()
            || output.write_all(b"\n").is_err()
            || output.flush().is_err()
        {
            break;
        }
        // A malformed binary frame cannot be resynchronized safely.
        if fatal || reply["status"] == "bye" {
            break;
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn frames_are_bounded_and_finite() {
        assert!(read_audio(&mut &[][..], MAX_SAMPLES + 1).is_err());
        assert!(read_audio(&mut &[][..], 0).is_err());
        assert!(read_audio(&mut &[][..], 1).is_err());
        assert!(read_audio(&mut &f32::NAN.to_le_bytes()[..], 1).is_err());
        assert_eq!(
            read_audio(&mut &0.5f32.to_le_bytes()[..], 1).unwrap(),
            vec![0.5]
        );
    }

    #[test]
    fn transcribe_defaults_to_the_dictation_profile() {
        let command: Command =
            serde_json::from_str(r#"{"command":"transcribe","samples":48}"#).unwrap();
        match command {
            Command::Transcribe {
                samples,
                quality,
                language,
            } => {
                assert_eq!(samples, 48);
                assert!(!quality);
                assert!(language.is_none());
            }
            _ => panic!("expected a transcribe command"),
        }
    }

    #[test]
    fn transcribe_accepts_the_file_quality_profile() {
        let command: Command = serde_json::from_str(
            r#"{"command":"transcribe","samples":48,"quality":true,"language":"it"}"#,
        )
        .unwrap();
        match command {
            Command::Transcribe {
                samples,
                quality,
                language,
            } => {
                assert_eq!(samples, 48);
                assert!(quality);
                assert_eq!(language.as_deref(), Some("it"));
            }
            _ => panic!("expected a transcribe command"),
        }
    }
}
