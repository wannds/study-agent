use crate::{ai, db, AppState};
use serde_json::{json, Value};
use std::{
    path::{Path as FsPath, PathBuf},
    process::Stdio,
    time::Duration,
};
use tokio::{
    io::{AsyncBufReadExt, AsyncWriteExt, BufReader},
    process::{Child, Command},
    sync::watch,
};

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ChatEngine {
    Pi,
    Legacy,
}

pub fn chat_engine() -> Result<ChatEngine, String> {
    match std::env::var("STUDY_CHAT_ENGINE")
        .unwrap_or_default()
        .trim()
        .to_ascii_lowercase()
        .as_str()
    {
        "" | "pi" => Ok(ChatEngine::Pi),
        "legacy" => Ok(ChatEngine::Legacy),
        other => Err(format!(
            "无效的助教引擎配置（STUDY_CHAT_ENGINE={other}），仅支持 pi 或 legacy"
        )),
    }
}

fn bundled_pi_root(executable: &FsPath, working_dir: &FsPath) -> PathBuf {
    let directory = executable.parent().unwrap_or(working_dir);
    let app = if directory
        .file_name()
        .is_some_and(|n| n.eq_ignore_ascii_case("bin"))
    {
        directory.parent().unwrap_or(working_dir)
    } else if directory.ends_with("target/release")
        || directory.ends_with("target/debug")
        || directory.ends_with(r"target\release")
        || directory.ends_with(r"target\debug")
    {
        directory
            .parent()
            .and_then(FsPath::parent)
            .unwrap_or(working_dir)
    } else {
        working_dir
    };
    app.join("runtime").join("pi")
}

pub fn pi_root() -> PathBuf {
    let cwd = std::env::current_dir().unwrap_or_else(|_| PathBuf::from("."));
    if let Some(root) = std::env::var_os("STUDY_PI_RUNTIME") {
        let root = PathBuf::from(root);
        return if root.is_absolute() {
            root
        } else {
            cwd.join(root)
        };
    }
    let exe = std::env::current_exe().unwrap_or_else(|_| cwd.join("study-agent.exe"));
    let candidate = bundled_pi_root(&exe, &cwd);
    if candidate.is_dir() {
        return candidate;
    }
    cwd.join("runtime").join("pi")
}

pub fn node_binary(root: &FsPath) -> Result<PathBuf, String> {
    if let Some(explicit) = std::env::var_os("STUDY_NODE_BIN") {
        let path = PathBuf::from(explicit);
        if path.is_file() {
            return Ok(path);
        }
        return Err(format!(
            "指定的 Node 运行时不存在：{}",
            path.display()
        ));
    }

    #[cfg(windows)]
    let bundled = root.join("node").join("node.exe");
    #[cfg(not(windows))]
    let bundled = root.join("node").join("bin").join("node");
    if bundled.is_file() {
        return Ok(bundled);
    }

    if let Some(path_var) = std::env::var_os("PATH") {
        #[cfg(windows)]
        let candidates = ["node.exe", "node.cmd"];
        #[cfg(not(windows))]
        let candidates = ["node"];
        for dir in std::env::split_paths(&path_var) {
            for name in candidates {
                let candidate = dir.join(name);
                if candidate.is_file() {
                    return Ok(candidate);
                }
            }
        }
    }

    Err("未找到可用的 Node 运行时，请运行 scripts\\prepare-pi-runtime.py 或重新解压完整安装包".into())
}

struct WorkerGuard {
    child: Child,
    #[cfg(windows)]
    job: Option<crate::video::process_job::Job>,
}

impl WorkerGuard {
    fn new(child: Child) -> Result<Self, String> {
        #[cfg(windows)]
        let job = {
            let pid = child.id().ok_or("Pi 助教进程没有 PID")?;
            Some(crate::video::process_job::attach(pid).map_err(|e| format!("无法绑定 Pi 进程组：{e}"))?)
        };
        Ok(Self {
            child,
            #[cfg(windows)]
            job,
        })
    }

    async fn terminate(&mut self) {
        #[cfg(windows)]
        if let Some(job) = &self.job {
            job.terminate();
        }
        let _ = self.child.kill().await;
        let _ = tokio::time::timeout(Duration::from_secs(2), self.child.wait()).await;
    }
}

impl Drop for WorkerGuard {
    fn drop(&mut self) {
        #[cfg(windows)]
        if let Some(job) = &self.job {
            job.terminate();
        }
        let _ = self.child.start_kill();
    }
}

fn canonical_parts_to_pi_content(parts: &[Value]) -> Vec<Value> {
    let mut out = Vec::with_capacity(parts.len());
    for part in parts {
        match part["type"].as_str() {
            Some("text") => {
                if let Some(text) = part["text"].as_str() {
                    out.push(json!({"type": "text", "text": text}));
                }
            }
            Some("image_url") => {
                if let Some(url) = part.pointer("/image_url/url").and_then(Value::as_str) {
                    if let Some((head, data)) = url.split_once(',') {
                        if let Some(mime) = head
                            .strip_prefix("data:")
                            .and_then(|h| h.strip_suffix(";base64"))
                        {
                            out.push(json!({
                                "type": "image",
                                "mimeType": mime,
                                "data": data,
                            }));
                        }
                    }
                }
            }
            _ => {}
        }
    }
    out
}

fn format_lesson_context(
    lesson: &db::Lesson,
    catalog: &[(String, String)],
    images: &crate::video::LessonImages,
) -> String {
    let image_note = if images.loaded_count > 0 && images.missing_count == 0 {
        format!(
            "当前章节共附带 {} 张课程截图（按时间节点排列）；请结合图片与字幕回答，无法辨认处明确说明，不要推测",
            images.loaded_count
        )
    } else if images.loaded_count > 0 && images.missing_count > 0 {
        format!(
            "当前章节共附带 {} 张课程截图，另有 {} 张本地截图文件缺失未能发送；请仅依据已发送图片和文字回答，不要声称看过未发送的画面",
            images.loaded_count, images.missing_count
        )
    } else if images.referenced_count > 0 && images.loaded_count == 0 {
        format!(
            "注意：当前章节包含 {} 处截图链接，但本地截图文件缺失或不可用，本次未发送任何图片。请明确告知学生截图缺失，仅依据文字回答，绝对不要声称看过画面或推测图片内容",
            images.referenced_count
        )
    } else {
        "当前章节没有附带截图；若需要查看本课程其他章节的截图，请调用 read_lesson_images 工具，不要推测未看过的画面".to_string()
    };

    format!(
        "当前章节：{}\n章节编号：{}\n来源：{}\n课程目录：{}\n以下是原文片段（最多 10000 字符；完整原文 {} 字符，必要时用 read_lesson 分页读取）。{}：\n<course_material>\n{}\n</course_material>",
        lesson.title,
        lesson.id,
        lesson.source_label,
        serde_json::to_string(catalog).unwrap_or_default(),
        lesson.content.chars().count(),
        image_note,
        ai::cut(&lesson.content, 10000)
    )
}

async fn wait_cancel(cancel_rx: &mut watch::Receiver<bool>) {
    if *cancel_rx.borrow() {
        return;
    }
    if cancel_rx.wait_for(|v| *v).await.is_err() {
        std::future::pending::<()>().await;
    }
}

async fn write_line(stdin: &mut tokio::process::ChildStdin, value: &Value) -> Result<(), String> {
    let mut bytes = serde_json::to_vec(value).map_err(|e| format!("序列化 Pi 消息失败：{e}"))?;
    bytes.push(b'\n');
    stdin
        .write_all(&bytes)
        .await
        .map_err(|e| format!("向 Pi 助教进程写入失败：{e}"))?;
    stdin
        .flush()
        .await
        .map_err(|e| format!("刷新 Pi 助教输入失败：{e}"))?;
    Ok(())
}

pub async fn chat(
    state: &AppState,
    cfg: &ai::ModelConfig,
    role: &str,
    job: &db::Job,
    lesson: &db::Lesson,
    mut cancel_rx: watch::Receiver<bool>,
) -> Result<Value, String> {
    if !cfg.ready() {
        return Err("请先在设置中配置模型接口和模型名称".into());
    }
    if *cancel_rx.borrow() {
        return Err("任务已取消，可手动重试".into());
    }

    let question = serde_json::from_str::<Value>(&job.payload)
        .map_err(|e| e.to_string())?["question"]
        .as_str()
        .unwrap_or("")
        .to_string();
    let catalog: Vec<(String, String)> =
        sqlx::query_as("SELECT id,title FROM lessons WHERE course_id=? ORDER BY ordinal")
            .bind(&lesson.course_id)
            .fetch_all(&state.pool)
            .await
            .map_err(|e| e.to_string())?;
    let past: Vec<db::Message> = sqlx::query_as(
        "SELECT * FROM messages WHERE lesson_id=? AND created_at<? ORDER BY created_at DESC LIMIT 8",
    )
    .bind(&lesson.id)
    .bind(job.created_at)
    .fetch_all(&state.pool)
    .await
    .map_err(|e| e.to_string())?;

    let initial_images = crate::video::lesson_image_parts_report(state, lesson).await?;
    let lesson_text = format_lesson_context(lesson, &catalog, &initial_images);

    let first_user = if initial_images.loaded_count > 0 {
        let mut content = vec![json!({"type": "text", "text": lesson_text})];
        content.extend(canonical_parts_to_pi_content(&initial_images.parts));
        json!({"role": "user", "content": content})
    } else {
        json!({"role": "user", "content": lesson_text})
    };

    let mut initial_messages = vec![first_user];
    for m in past.into_iter().rev() {
        initial_messages.push(json!({
            "role": m.role,
            "content": ai::cut(&m.content, 2500),
        }));
    }

    let root = pi_root();
    let worker = root.join("worker.mjs");
    if !worker.is_file() {
        return Err(format!(
            "缺少 Pi 助教运行脚本：{}。请确认 runtime\\pi 完整。",
            worker.display()
        ));
    }
    let node_bin = node_binary(&root)?;

    let mut cmd = Command::new(&node_bin);
    cmd.arg(&worker)
        .current_dir(&root)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .kill_on_drop(true);
    #[cfg(windows)]
    cmd.creation_flags(0x08000000);

    let mut child = cmd
        .spawn()
        .map_err(|e| format!("启动 Pi 助教进程失败：{e}"))?;
    let mut stdin = child.stdin.take().ok_or("无法打开 Pi 助教输入流")?;
    let stdout = child.stdout.take().ok_or("无法打开 Pi 助教输出流")?;
    let stderr = child.stderr.take().ok_or("无法打开 Pi 助教错误流")?;
    let mut guard = WorkerGuard::new(child)?;

    let stderr_task = tokio::spawn(async move {
        let mut lines = BufReader::new(stderr).lines();
        let mut tail = Vec::new();
        while let Ok(Some(line)) = lines.next_line().await {
            if !line.trim().is_empty() {
                tail.push(ai::cut(&line, 500));
                if tail.len() > 8 {
                    tail.remove(0);
                }
            }
        }
        tail.join(" | ")
    });

    let start_payload = json!({
        "type": "start",
        "job_id": job.id,
        "system_prompt": ai::TUTOR_SYSTEM_PROMPT,
        "initial_messages": initial_messages,
        "prompt": question,
        "tools": ai::pi_tool_definitions(),
        "model": {
            "id": cfg.model,
            "protocol": cfg.protocol,
            "supports_images": cfg.options.supports_images,
        },
        "limits": {
            "max_model_calls": 4,
            "max_tool_calls_per_turn": 6,
        }
    });
    write_line(&mut stdin, &start_payload).await?;

    let mut sources = vec![json!({
        "lesson_id": lesson.id,
        "title": lesson.title,
        "source": lesson.source_label,
    })];
    let mut lines = BufReader::new(stdout).lines();

    let outcome: Result<(String, Value), String> = loop {
        let next_line = tokio::select! {
            biased;
            _ = wait_cancel(&mut cancel_rx) => {
                let _ = write_line(&mut stdin, &json!({"type": "abort"})).await;
                let _ = tokio::time::timeout(Duration::from_millis(300), guard.child.wait()).await;
                guard.terminate().await;
                break Err("任务已取消，可手动重试".into());
            }
            line = lines.next_line() => {
                match line {
                    Ok(Some(l)) => l,
                    Ok(None) => {
                        let status = tokio::time::timeout(Duration::from_secs(2), guard.child.wait())
                            .await
                            .ok()
                            .and_then(Result::ok);
                        let err_tail = stderr_task.await.unwrap_or_default();
                        let detail = if !err_tail.is_empty() {
                            ai::cut(&err_tail, 300)
                        } else if let Some(st) = status {
                            format!("退出状态 {st}")
                        } else {
                            "未返回结果".into()
                        };
                        break Err(format!("Pi 助教进程提前结束：{detail}"));
                    }
                    Err(e) => break Err(format!("读取 Pi 助教输出失败：{e}")),
                }
            }
        };

        if next_line.len() > 32 * 1024 * 1024 {
            guard.terminate().await;
            break Err("Pi 助教消息超过 32 MB 限制".into());
        }
        let msg: Value = match serde_json::from_str(&next_line) {
            Ok(v) => v,
            Err(e) => {
                guard.terminate().await;
                break Err(format!("Pi 助教返回无效协议消息：{e}"));
            }
        };

        match msg["type"].as_str() {
            Some("llm_request") => {
                let req_id = msg["id"].as_str().unwrap_or("").to_string();
                let messages = msg["messages"].as_array().cloned().unwrap_or_default();
                let tools = msg.get("tools").filter(|v| !v.is_null()).cloned();
                let llm_res = tokio::select! {
                    biased;
                    _ = wait_cancel(&mut cancel_rx) => {
                        let _ = write_line(&mut stdin, &json!({"type": "abort"})).await;
                        guard.terminate().await;
                        break Err("任务已取消，可手动重试".into());
                    }
                    res = ai::complete(state, cfg, &messages, tools) => res,
                };
                let reply = match llm_res {
                    Ok(message) => json!({
                        "type": "llm_response",
                        "id": req_id,
                        "ok": true,
                        "message": message,
                    }),
                    Err(err) => json!({
                        "type": "llm_response",
                        "id": req_id,
                        "ok": false,
                        "error": err,
                    }),
                };
                if let Err(e) = write_line(&mut stdin, &reply).await {
                    guard.terminate().await;
                    break Err(e);
                }
            }
            Some("tool_request") => {
                let req_id = msg["id"].as_str().unwrap_or("").to_string();
                let name = msg["name"].as_str().unwrap_or("");
                let args = msg.get("arguments").cloned().unwrap_or_else(|| json!({}));

                let exec_res = ai::execute_tool(state, &lesson.course_id, name, &args).await;
                let (is_error, answer) = match exec_res {
                    Ok(v) => (false, v),
                    Err(e) => (true, json!({"error": e})),
                };

                if let Some(id) = answer.get("lesson_id").and_then(Value::as_str) {
                    if !sources.iter().any(|s| s["lesson_id"] == id) {
                        sources.push(json!({
                            "lesson_id": id,
                            "title": answer["title"],
                            "source": answer["source"],
                        }));
                    }
                }
                if let Some(hits) = answer.get("matches").and_then(Value::as_array) {
                    for hit in hits {
                        if !sources.iter().any(|s| s["lesson_id"] == hit["lesson_id"]) {
                            sources.push(json!({
                                "lesson_id": hit["lesson_id"],
                                "title": hit["title"],
                                "source": hit["source"],
                            }));
                        }
                    }
                }

                sqlx::query(
                    "INSERT INTO job_events(job_id,tool,detail,created_at) VALUES(?,?,?,?)",
                )
                .bind(&job.id)
                .bind(name)
                .bind(ai::cut(&args.to_string(), 600))
                .bind(db::now())
                .execute(&state.pool)
                .await
                .map_err(|e| e.to_string())?;
                sqlx::query("UPDATE jobs SET stage=?,updated_at=? WHERE id=?")
                    .bind(format!("调用工具：{}", name))
                    .bind(db::now())
                    .bind(&job.id)
                    .execute(&state.pool)
                    .await
                    .map_err(|e| e.to_string())?;

                let mut followup_message = Value::Null;
                if !is_error && name == "read_lesson_images" {
                    let image_id = answer
                        .get("lesson_id")
                        .and_then(Value::as_str)
                        .unwrap_or("");
                    if let Ok(target) = db::lesson(&state.pool, image_id).await {
                        if target.course_id == lesson.course_id {
                            let img_report =
                                crate::video::lesson_image_parts_report(state, &target).await?;
                            if img_report.loaded_count > 0 {
                                let header = if img_report.missing_count > 0 {
                                    format!(
                                        "章节「{}」的截图（按时间节点排列；共发送 {} 张，另有 {} 张本地截图文件缺失未发送，请勿推测缺失画面）：",
                                        target.title, img_report.loaded_count, img_report.missing_count
                                    )
                                } else {
                                    format!(
                                        "章节「{}」的截图（按时间节点排列）：",
                                        target.title
                                    )
                                };
                                let mut parts = vec![json!({"type": "text", "text": header})];
                                parts.extend(canonical_parts_to_pi_content(&img_report.parts));
                                followup_message = json!({
                                    "role": "user",
                                    "content": parts,
                                });
                                if !sources.iter().any(|s| s["lesson_id"] == target.id) {
                                    sources.push(json!({
                                        "lesson_id": target.id,
                                        "title": target.title,
                                        "source": target.source_label,
                                    }));
                                }
                            }
                        }
                    }
                }

                let reply = json!({
                    "type": "tool_response",
                    "id": req_id,
                    "ok": !is_error,
                    "is_error": is_error,
                    "result": answer,
                    "error": if is_error { answer["error"].clone() } else { Value::Null },
                    "followup_message": followup_message,
                });
                if let Err(e) = write_line(&mut stdin, &reply).await {
                    guard.terminate().await;
                    break Err(e);
                }
            }
            Some("done") => {
                let text = msg["text"].as_str().unwrap_or("");
                if text.trim().is_empty() {
                    break Err("模型未返回文字内容，请检查模型配置后重试".into());
                }
                let meta = msg.get("meta").cloned().unwrap_or_else(|| json!({"engine": "pi"}));
                break Ok((ai::cut(text, 30000), meta));
            }
            Some("error") => {
                let err = msg["error"]
                    .as_str()
                    .unwrap_or("Pi 助教执行失败")
                    .to_string();
                break Err(err);
            }
            other => {
                tracing::warn!(kind=?other, "ignoring unexpected message from pi worker");
            }
        }
    };

    drop(stdin);
    let _ = tokio::time::timeout(Duration::from_millis(500), guard.child.wait()).await;
    guard.terminate().await;
    drop(guard);

    let (text, meta) = outcome?;

    let mut summary = meta.clone();
    if let Some(obj) = summary.as_object_mut() {
        obj.insert("route".into(), json!(role));
        obj.insert("initial_images".into(), json!(initial_images.loaded_count));
        if initial_images.missing_count > 0 {
            obj.insert("missing_images".into(), json!(initial_images.missing_count));
        }
    }
    sqlx::query("INSERT INTO job_events(job_id,tool,detail,created_at) VALUES(?,?,?,?)")
        .bind(&job.id)
        .bind("pi_agent")
        .bind(ai::cut(&summary.to_string(), 600))
        .bind(db::now())
        .execute(&state.pool)
        .await
        .map_err(|e| e.to_string())?;

    sqlx::query("INSERT OR IGNORE INTO messages(id,lesson_id,role,content,sources,created_at,job_id) VALUES(?,?,'assistant',?,?,?,?)")
        .bind(db::id())
        .bind(&lesson.id)
        .bind(&text)
        .bind(serde_json::to_string(&sources).unwrap())
        .bind(db::now())
        .bind(&job.id)
        .execute(&state.pool)
        .await
        .map_err(|e| e.to_string())?;

    Ok(json!({
        "message": text,
        "sources": sources,
        "engine": "pi",
        "route": role,
        "pi": summary,
    }))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn resolves_pi_root_from_bin_or_target() {
        assert_eq!(
            bundled_pi_root(
                FsPath::new("C:/Apps/Study Agent/bin/study-agent.exe"),
                FsPath::new("D:/other")
            ),
            PathBuf::from("C:/Apps/Study Agent/runtime/pi")
        );
        assert_eq!(
            bundled_pi_root(
                FsPath::new("E:/study-agent/target/release/study-agent.exe"),
                FsPath::new("E:/study-agent/target/release")
            ),
            PathBuf::from("E:/study-agent/runtime/pi")
        );
    }

    #[test]
    fn converts_canonical_image_parts_to_pi_blocks() {
        let parts = vec![
            json!({"type": "text", "text": "截图 00:01"}),
            json!({"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AAAA"}}),
        ];
        let pi_parts = canonical_parts_to_pi_content(&parts);
        assert_eq!(pi_parts.len(), 2);
        assert_eq!(pi_parts[0], json!({"type": "text", "text": "截图 00:01"}));
        assert_eq!(
            pi_parts[1],
            json!({"type": "image", "mimeType": "image/jpeg", "data": "AAAA"})
        );
    }
}
