//! CLI entrypoint for Phase 1 `curie-gateway` (HTTP/SSE gateway + native ops dashboard).

use std::env;
use std::path::PathBuf;
use std::process;
use std::thread;
use std::time::Duration;

use curie_gateway::dashboard::{collect_dashboard_snapshot, format_dashboard_table};
use curie_gateway::llm::DirectLlmClient;
use curie_gateway::server::{start_gateway, GatewayConfig};
use curie_gateway::upstream::LoopbackUpstream;
use curie_presence::companion_bff::CompanionBffClient;
use curie_presence::state::PresenceStore;

fn home_curie_dir() -> PathBuf {
    env::var_os("HOME")
        .map(PathBuf::from)
        .unwrap_or_else(|| PathBuf::from("."))
        .join(".curie")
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

fn run_dashboard(mut args: impl Iterator<Item = String>) {
    let mut as_json = false;
    let mut repo_root = env::current_dir().unwrap_or_else(|_| PathBuf::from("."));
    let mut curie_dir = home_curie_dir();

    while let Some(arg) = args.next() {
        match arg.as_str() {
            "--once" => {}
            "--json" => as_json = true,
            "--repo-root" => {
                repo_root = PathBuf::from(args.next().unwrap_or_else(|| {
                    eprintln!("--repo-root requires a path");
                    process::exit(2);
                }));
            }
            "--curie-dir" => {
                curie_dir = PathBuf::from(args.next().unwrap_or_else(|| {
                    eprintln!("--curie-dir requires a path");
                    process::exit(2);
                }));
            }
            other => {
                eprintln!("Unknown dashboard option: {other}");
                process::exit(2);
            }
        }
    }

    let snap = collect_dashboard_snapshot(&repo_root, &curie_dir);
    if as_json {
        println!("{}", snap.to_json_string());
    } else {
        print!("{}", format_dashboard_table(&snap));
    }
}

fn run_serve(mut args: impl Iterator<Item = String>) {
    let mut host = "127.0.0.1".to_string();
    let mut port: u16 = 8000;
    let mut web_dir = default_web_dir();
    let mut state_dir = home_curie_dir().join("presence");
    let mut upstream_url: Option<String> = None;
    let mut llm_url: Option<String> = None;
    let mut llm_model: Option<String> = None;
    let mut companion_url: Option<String> = None;
    let mut max_inflight: usize = 32;
    let mut max_per_owner: usize = 4;
    let mut reduced_motion = false;
    let mut print_addr = false;

    while let Some(arg) = args.next() {
        match arg.as_str() {
            "--host" => {
                host = args.next().unwrap_or_else(|| {
                    eprintln!("--host requires an address");
                    process::exit(2);
                });
            }
            "--port" => {
                let raw = args.next().unwrap_or_else(|| {
                    eprintln!("--port requires a number");
                    process::exit(2);
                });
                port = raw.parse().unwrap_or_else(|_| {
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
            "--upstream-url" => {
                upstream_url = Some(args.next().unwrap_or_else(|| {
                    eprintln!("--upstream-url requires a URL");
                    process::exit(2);
                }));
            }
            "--llm-url" => {
                llm_url = Some(args.next().unwrap_or_else(|| {
                    eprintln!("--llm-url requires a loopback URL");
                    process::exit(2);
                }));
            }
            "--llm-model" => {
                llm_model = Some(args.next().unwrap_or_else(|| {
                    eprintln!("--llm-model requires a model identifier");
                    process::exit(2);
                }));
            }
            "--companion-url" => {
                companion_url = Some(args.next().unwrap_or_else(|| {
                    eprintln!("--companion-url requires a loopback URL");
                    process::exit(2);
                }));
            }
            "--max-inflight" => {
                max_inflight = args.next().and_then(|v| v.parse().ok()).unwrap_or_else(|| {
                    eprintln!("Invalid --max-inflight");
                    process::exit(2);
                });
            }
            "--max-per-owner" => {
                max_per_owner = args.next().and_then(|v| v.parse().ok()).unwrap_or_else(|| {
                    eprintln!("Invalid --max-per-owner");
                    process::exit(2);
                });
            }
            "--reduced-motion" => reduced_motion = true,
            "--print-addr" => print_addr = true,
            other => {
                eprintln!("Unknown serve option: {other}");
                process::exit(2);
            }
        }
    }

    let api_auth_token = env::var("CURIE_API_AUTH_TOKEN")
        .ok()
        .map(|s| s.trim().to_string())
        .filter(|s| !s.is_empty());

    let upstream = match upstream_url {
        Some(raw) => match LoopbackUpstream::parse(&raw, api_auth_token.clone()) {
            Ok(u) => Some(u),
            Err(err) => {
                eprintln!("Invalid --upstream-url: {err}");
                process::exit(2);
            }
        },
        None => None,
    };

    let direct_llm = match llm_url {
        Some(raw) => match DirectLlmClient::new(&raw, llm_model) {
            Ok(client) => Some(client),
            Err(err) => {
                eprintln!("Invalid --llm-url: {err}");
                process::exit(2);
            }
        },
        None => None,
    };

    let companion_bff = match companion_url {
        Some(raw) => match CompanionBffClient::from_env(&raw) {
            Ok(client) => Some(client),
            Err(err) => {
                eprintln!("Invalid --companion-url: {err}");
                process::exit(2);
            }
        },
        None => None,
    };

    let presence = match PresenceStore::new(state_dir.clone(), None, reduced_motion) {
        Ok(p) => p,
        Err(err) => {
            eprintln!("Presence store init error: {err}");
            process::exit(2);
        }
    };

    let workspace_root = env::current_dir().unwrap_or_else(|_| PathBuf::from("."));
    let cfg = GatewayConfig {
        host,
        port,
        web_dir,
        workspace_root,
        state_dir,
        api_auth_token,
        upstream,
        direct_llm,
        companion_bff,
        max_inflight,
        max_per_owner,
        lease_ttl: Duration::from_secs(90),
        replay_ttl: Duration::from_secs(300),
    };

    let running = match start_gateway(cfg, presence) {
        Ok(r) => r,
        Err(err) => {
            eprintln!("Failed to bind curie-gateway: {err}");
            process::exit(1);
        }
    };

    if print_addr {
        println!("LISTENING http://{}", running.addr);
    } else {
        println!(
            "Curie Gateway (Rust Phase 1) listening at http://{}\nPress Ctrl-C to stop.",
            running.addr
        );
    }

    loop {
        thread::sleep(Duration::from_secs(60));
    }
}

fn main() {
    let mut args = env::args().skip(1);
    match args.next().as_deref() {
        Some("serve") => run_serve(args),
        Some("dashboard") => run_dashboard(args),
        Some("--help") | Some("-h") | None => {
            println!(
                "curie-gateway <serve|dashboard> [options]\n\n\
                 Subcommands:\n\
                   serve      Start native Rust HTTP/SSE API gateway & Presence HUD\n\
                   dashboard  Print instant native operational dashboard snapshot"
            );
        }
        Some(other) => {
            eprintln!("Unknown subcommand: {other}");
            process::exit(2);
        }
    }
}
