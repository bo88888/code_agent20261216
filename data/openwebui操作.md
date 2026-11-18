1. # 创建 
/media/openwebui路径下的文件夹
# 导入镜像
docker load -i open-webui-arm64.tar
确认镜像已导入：
docker images | grep open-webui
然后创建聊天数据目录：
mkdir -p /media/openwebui/data
# 启动 Open WebUI：创建并启动容器，端口号是3000
docker run -d \
  --name open-webui \
  --restart unless-stopped \
  -p 3000:8080 \
  --add-host host.docker.internal:host-gateway \
  -e OFFLINE_MODE=true \
  -e ENABLE_OLLAMA_API=false \
  -v /media/openwebui/data:/app/backend/data \
  open-webui-arm64:offline-v1

  一行代码
  docker run -d --name open-webui --restart unless-stopped -p 3000:8080 --add-host host.docker.internal:host-gateway -e OFFLINE_MODE=true -e ENABLE_OLLAMA_API=false -v /media/openwebui/data:/app/backend/data open-webui-arm64:offline-v1


查看日志：
docker logs -f open-webui
# 启动后，用浏览器访问：
http://服务器IP:3000


检查本机能否访问
curl -I http://127.0.0.1:3000



# 如果服务器上能访问，Windows 浏览器打不开，在 Windows PowerShell 运行：
Test-NetConnection 192.168.2.201 -Port 3000
把 IP 换成服务器实际 IP。



2. Qwen3-32B模型

ls -lh /media/Qwen3-32B/Qwen3-32B
有对应文件夹的
如果能看到 config.json、多个 model-xxxxx.safetensors 等文件


# 检查 GPU，并停止 14B
先看四张卡的使用情况：
ixsmi


# 启动 Qwen3-32B
docker run -d \
  --name qwen3-32b-vllm \
  --device=/dev/iluvatar0 \
  --device=/dev/iluvatar1 \
  --device=/dev/iluvatar2 \
  --device=/dev/iluvatar3 \
  --device=/dev/itrctl \
  --device=/dev/itrlink \
  -e IX_VISIBLE_DEVICES=0,1,2,3 \
  --shm-size=8g \
  -p 8001:8000 \
  -v /usr/local/corex-5.0.0:/host-corex:ro \
  -v /media/Qwen3-32B/Qwen3-32B:/models/Qwen3-32B:ro \
  --entrypoint /bin/bash \
  qwen3-14b-corex:arm64-migrate-v1 \
  -c '
    export LD_LIBRARY_PATH="/host-corex/lib64:/host-corex/lib:${LD_LIBRARY_PATH}"
    exec vllm serve /models/Qwen3-32B \
      --served-model-name Qwen3-32B \
      --host 0.0.0.0 \
      --port 8000 \
      --tensor-parallel-size 4 \
      --dtype bfloat16 \
      --max-model-len 4096 \
      --gpu-memory-utilization 0.85 \
      --enable-auto-tool-choice \
      --tool-call-parser hermes
  '

 一行代码
 docker run -d --name qwen3-32b-vllm --device=/dev/iluvatar0 --device=/dev/iluvatar1 --device=/dev/iluvatar2 --device=/dev/iluvatar3 --device=/dev/itrctl --device=/dev/itrlink -e IX_VISIBLE_DEVICES=0,1,2,3 --shm-size=8g -p 8001:8000 -v /usr/local/corex-5.0.0:/host-corex:ro -v /media/Qwen3-32B/Qwen3-32B:/models/Qwen3-32B:ro --entrypoint /bin/bash qwen3-14b-corex:arm64-migrate-v1 -c 'export LD_LIBRARY_PATH="/host-corex/lib64:/host-corex/lib:${LD_LIBRARY_PATH}"; exec vllm serve /models/Qwen3-32B --served-model-name Qwen3-32B --host 0.0.0.0 --port 8000 --tensor-parallel-size 4 --dtype bfloat16 --max-model-len 4096 --gpu-memory-utilization 0.85 --enable-auto-tool-choice --tool-call-parser hermes'


这里的 8001:8000 表示：宿主机使用 8001，容器内部使用 8000。

查看启动日志：（等一会儿启动时间有点长）
docker logs -f --tail 100 qwen3-32b-vllm

等待加载完成后按 Ctrl+C 退出日志，然后检查：
curl --noproxy '*' http://127.0.0.1:8001/v1/models

curl --noproxy '*' -m 300 localhost:8001/v1/chat/completions -H 'Content-Type: application/json' -d '{"model":"Qwen3-32B","messages":[{"role":"user","content":"你好"}],"max_tokens":512}'

如果返回包含 Qwen3-32B 的 JSON，说明模型接口已经启动。

# 如果没有内存操作
停止现有 14B 服务：
docker stop qwen3-14b-vllm

14B：http://host.docker.internal:8000/v1
32B：http://host.docker.internal:8001/v1



3. # Openwebui设置选择模型

选择模型
右下角... 编辑
左边栏有个外部连接
添加Qwen3-32B连接
http://host.docker.internal:8001/v1

14B：http://host.docker.internal:8000/v1
32B：http://host.docker.internal:8001/v1

# 找到模型但是无回答
找到 Qwen3-14B，点击编辑。
找到 高级参数 / Advanced Params → Function Calling（函数调用）。
选择 Legacy（旧版）。
保存后，新建一个对话，选择 Qwen3-32B，发送“你好”测试。