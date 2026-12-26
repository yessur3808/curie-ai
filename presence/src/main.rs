//! CLI entrypoint for the zero-dependency Rust `curie-presence` binary.

use std::env;
use std::path::PathBuf;
use std::process;
use std::thread;
use std::time::Duration;

use curie_presence::companion_bff::CompanionBffClient;
use curie_presence::http::start_server_with_bff;
use curie_presence::state::PresenceStore;

fn default_state_dir() -> PathBuf {
    env::var_os("HOME")
        .map(PathBuf::from)
        .unwrap_or_else(|| PathBuf::from("."))
        .join(".curie")
        .join("presence")
}

fn default_web_dir() -> PathBuf {
    if let Ok(exe) = env::current_exe() {
        for ancestor in exe.ancestors() {
            let candidate = ancestor.join("web").join("presence");
            if candidate.join("index.html").is_file() {
                return candidate;
            }
        }
    }
    PathBuf::from("web").join("presence")
}

fn main() {
    let mut port: u16 = 0;
    let mut web_dir = default_web_dir();
    let mut state_dir = default_state_dir();
    let mut backend_url: Option<String> = None;
    let mut companion_url: Option<String> = None;
    let mut reduced_motion = false;
    let mut print_addr = false;

    let mut args = env::args().skip(1);
    while let Some(arg) = args.next() {
        match arg.as_str() {
            "--port" => {
                let raw = args.next().unwrap_or_else(|| {
                    eprintln!("--port requires a number");
                    process::exit(2);
                });
                port = raw.parse::<u16>().unwrap_or_else(|_| {
                    eprintln!("Invalid --port: {raw}");
                    process::exit(2);
                });
            }
            "--web-dir" => {
                web_dir = PathBuf::from(args.next().unwrap_or_else(|| {
                    eprintln!("--web-dir requires a path");
                    process::exit(2);
                }));
            }
            "--state-dir" => {
                state_dir = PathBuf::from(args.next().unwrap_or_else(|| {
                    eprintln!("--state-dir requires a path");
                    process::exit(2);
                }));
            }
            "--backend-url" => {
                backend_url = Some(args.next().unwrap_or_else(|| {
                    eprintln!("--backend-url requires a URL");
                    process::exit(2);
                }));
            }
            "--companion-url" => {
                companion_url = Some(args.next().unwrap_or_else(|| {
                    eprintln!("--companion-url requires a loopback URL (e.g. http://127.0.0.1:8010/companion/v1)");
                    process::exit(2);
                }));
            }
            "--reduced-motion" => reduced_motion = true,
            "--print-addr" => print_addr = true,
            "--help" | "-h" => {
                println!(
                    "curie-presence [--port N] [--web-dir PATH] [--state-dir PATH] [--backend-url URL] [--reduced-motion] [--print-addr]"
                );
                return;
            }
            other => {
                eprintln!("Unknown argument: {other}");
                process::exit(2);
            }
        }
    }

    let store = match PresenceStore::new(state_dir, backend_url.as_deref(), reduced_motion) {
        Ok(s) => s,
        Err(err) => {
            eprintln!("Configuration error: {err}");
            process::exit(2);
        }
    };

    let bff_client = match companion_url {
        Some(raw) => match CompanionBffClient::from_env(&raw) {
            Ok(c) => Some(c),
            Err(err) => {
                eprintln!("Invalid --companion-url: {err}");
                process::exit(2);
            }
        },
        None => None,
    };

    let server = match start_server_with_bff(port, web_dir, store, bff_client) {
        Ok(s) => s,
        Err(err) => {
            eprintln!("Failed to bind loopback server: {err}");
            process::exit(1);
        }
    };

    if print_addr {
        println!("LISTENING http://{}", server.addr);
    } else {
        println!(
            "Curie Presence HUD (Rust runtime) listening at http://{}\n\
             Feature flags default OFF: wake_listening=false, pilot_enabled=false, cloud_fast_lane=false.\n\
             Press Ctrl-C to stop.",
            server.addr
        );
    }

    loop {
        thread::sleep(Duration::from_secs(60));
    }
}
