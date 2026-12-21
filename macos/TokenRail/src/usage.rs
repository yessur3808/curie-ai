//! Only normalized usage crosses the persistence boundary.
use serde::{Deserialize, Serialize};
use serde_json::Value;

#[derive(Default, Clone, Copy, Debug, PartialEq, Serialize, Deserialize)]
pub struct Usage {
    pub input: u64,
    pub output: u64,
    pub cached: u64,
    pub write: u64,
    pub cost: f64,
    // Count all tokens, including those already covered by a supplied charge.
    pub prepaid: u64,
}

impl Usage {
    pub fn tokens(self) -> u64 {
        self.input + self.output + self.cached + self.write + self.prepaid
    }
    pub fn add(&mut self, other: Usage) {
        self.input += other.input;
        self.output += other.output;
        self.cached += other.cached;
        self.write += other.write;
        self.prepaid += other.prepaid;
        self.cost += other.cost;
    }
}

pub fn valid_name(name: &str) -> Result<(), String> {
    if name.is_empty() || name.len() > 160 || name.chars().any(char::is_control) {
        return Err("Use a model name of 1–160 bytes".into());
    }
    Ok(())
}

pub fn parse(value: &Value, alias: Option<&str>) -> Result<(String, Usage), String> {
    let v = value
        .get("response")
        .filter(|r| r.is_object())
        .unwrap_or(value);
    let name = alias
        .or_else(|| v["model"].as_str())
        .or_else(|| v["modelVersion"].as_str())
        .ok_or("Pass the model name after record")?
        .trim();
    valid_name(name)?;
    let u = v
        .get("usageMetadata")
        .or_else(|| v.get("usage"))
        .unwrap_or(v);
    let number = |paths: &[&str]| -> Result<Option<u64>, String> {
        for path in paths {
            if let Some(n) = u.pointer(path).filter(|n| !n.is_null()) {
                return n
                    .as_u64()
                    .filter(|n| *n <= 1_000_000_000_000)
                    .map(Some)
                    .ok_or_else(|| format!("Invalid count for {path}"));
            }
        }
        Ok(None)
    };
    let input = number(&[
        "/input_tokens",
        "/prompt_tokens",
        "/promptTokenCount",
        "/prompt_eval_count",
    ])?;
    let output = number(&[
        "/output_tokens",
        "/completion_tokens",
        "/candidatesTokenCount",
        "/eval_count",
    ])?;
    let cached = number(&[
        "/cache_read_input_tokens",
        "/prompt_tokens_details/cached_tokens",
        "/input_tokens_details/cached_tokens",
        "/prompt_cache_hit_tokens",
        "/cachedContentTokenCount",
        "/cached_tokens",
    ])?;
    let write = number(&["/cache_creation_input_tokens"])?;
    let cost = v
        .get("cost")
        .or_else(|| u.get("cost"))
        .filter(|n| !n.is_null());
    if [input, output, cached, write].iter().all(Option::is_none) && cost.is_none() {
        return Err("Expected a completed response with usage or a cost delta".into());
    }
    let mut usage = Usage {
        input: input.unwrap_or(0) + number(&["/toolUsePromptTokenCount"])?.unwrap_or(0),
        output: output.unwrap_or(0) + number(&["/thoughtsTokenCount"])?.unwrap_or(0),
        cached: cached.unwrap_or(0),
        write: write.unwrap_or(0),
        ..Usage::default()
    };
    // Anthropic reports cache reads separately. Other formats include them in input.
    if u.get("cache_read_input_tokens").is_none() {
        usage.input = usage
            .input
            .checked_sub(usage.cached)
            .ok_or("Cache count exceeds input")?;
    }
    if let Some(n) = cost {
        let cost = n
            .as_f64()
            .filter(|n| (0.0..=1e12).contains(n))
            .ok_or("Invalid cost")?;
        usage = Usage {
            cost,
            prepaid: usage.tokens(),
            ..Usage::default()
        };
    }
    Ok((name.into(), usage))
}
