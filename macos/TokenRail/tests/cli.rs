use std::{
    io::Write,
    process::{Command, Stdio},
};

#[test]
fn tap_keeps_the_response_out_of_storage_and_malformed_input_does_not_change_it() {
    let dir = std::env::temp_dir().join(format!("tokenrail-cli-{}", std::process::id()));
    std::fs::create_dir(&dir).unwrap();
    let invoke = |action: &str, input: &str| {
        let mut child = Command::new(env!("CARGO_BIN_EXE_tokenrail"))
            .env("TOKENRAIL_HOME", &dir)
            .arg(action)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
            .unwrap();
        child
            .stdin
            .take()
            .unwrap()
            .write_all(input.as_bytes())
            .unwrap();
        child.wait_with_output().unwrap()
    };
    let payload = r#"{"model":"my-model","response":"private response","prompt_eval_count":100,"eval_count":7}"#;
    let result = invoke("tap", payload);
    assert!(result.status.success());
    assert_eq!(result.stdout, payload.as_bytes());
    let filename = dir.join("usage.json");
    let data = std::fs::read_to_string(&filename).unwrap();
    assert!(!data.contains("private response"));
    assert!(!invoke("record", "bad json").status.success());
    assert_eq!(data, std::fs::read_to_string(filename).unwrap());
    assert!(
        String::from_utf8(invoke("status", "").stdout)
            .unwrap()
            .contains("my-model\t107 tokens")
    );
    std::fs::remove_dir_all(dir).unwrap();
}
