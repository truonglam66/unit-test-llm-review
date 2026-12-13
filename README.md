# unit-test-llm-review

Bộ công cụ dòng lệnh dùng LLM để **review, sửa và kiểm chứng unit test** cho project TypeScript / JavaScript
(Jest, Vitest), cùng pipeline sinh test nhiều tầng có đo mutation score (Stryker).

- **Review** file test theo rubric 7 tiêu chí, xuất báo cáo Markdown / JSON và biểu đồ tổng hợp.
- **Lọc** nhận xét đúng / sai để đo precision của LLM.
- **Sửa** test theo các nhận xét đúng, rồi **kiểm chứng** bằng code coverage và mutation thật, không dựa vào LLM tự nhận.
- **Loop** review → sửa → đo đến khi đạt điều kiện dừng.
- Chạy với nhiều AI: Claude (Claude Code hoặc API), ChatGPT, Gemini, Ollama, dịch vụ chuẩn OpenAI.

## Bắt đầu nhanh

```bash
git clone https://github.com/truonglam66/unit-test-llm-review.git
cd unit-test-llm-review/demo
npm install
python3 -m venv .venv && .venv/bin/pip install matplotlib
./check-ai                      # kiểm tra AI; chưa cấu hình thì in hướng dẫn

# Review test của một project khác (chạy từ thư mục gốc project đó)
cd ~/code/my-project
~/code/unit-test-llm-review/demo/review-tests src/foo/__tests__/bar.spec.ts
```

Yêu cầu: Node.js 18+, Python 3.10+, và một AI (mặc định Claude Code đã đăng nhập).

Hướng dẫn đầy đủ, cấu hình AI và bảng mã lỗi: [demo/README.md](demo/README.md).
