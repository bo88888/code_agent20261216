from core.schema import ExecutionContext
from services.postprocess_service.processor import run_false_alarm_filter, run_qb_fusion

class PostprocessAgent:

    def run(self, context: ExecutionContext, progress=None) -> ExecutionContext:
        def emit(j, state, message):
            if j == 0:
                print(f"[虚警剔除] task={context.request.task_id} {message}", flush=True)
            if progress is not None:
                progress(j, state, message)

        emit(0, "active", "开始虚警剔除：汇集检测结果，检查检测框长宽及归一化中心坐标")
        region = context.parsed_requirement.get("target_region", {})
        # 1. 虚警剔除
        filter_stats = {}
        filtered_dets = run_false_alarm_filter(context.tool_results, region, stats=filter_stats)
        reasons = "、".join(
            f"{reason}={count}"
            for reason, count in filter_stats["rejection_reasons"].items()
        ) or "无"
        message = (
            f"几何校验完成：输入 {filter_stats['input_count']} 个，"
            f"检查 {filter_stats['checked_count']} 个，"
            f"剔除 {filter_stats['rejected_count']} 个，"
            f"无几何字段保留 {filter_stats['skipped_count']} 个，"
            f"输出 {filter_stats['retained_count']} 个；异常原因：{reasons}。"
            "深度学习识别结果沿用前序模型输出，本阶段未执行独立二次模型复核。"
        )
        emit(0, "success", message)
        # 2. 融合
        need_spatial_fusion = bool(
            context.request.output_requirements.get("need_spatial_fusion", True)
        )
        emit(1, "active", "开始空间融合" if need_spatial_fusion else "检查空间融合策略")
        fused_targets = (
            run_qb_fusion(filtered_dets)
            if need_spatial_fusion
            else filtered_dets
        )

        emit(1, "success" if need_spatial_fusion else "skipped",
             f"空间融合完成，输出 {len(fused_targets)} 个目标" if need_spatial_fusion else "请求指定不执行空间融合")
        emit(2, "active", "开始汇总后处理结果")
        context.metadata["fused_targets"] = fused_targets
        context.metadata["postprocess_summary"] = {
            "false_alarm_filter": filter_stats,
            "false_alarm_filter_message": message,
            "filtered_detection_count": len(filtered_dets),
            "fused_target_count": len(fused_targets),
            "spatial_fusion_executed": need_spatial_fusion,
        }
        emit(2, "success", f"结果汇总完成，共 {len(fused_targets)} 个目标")
        return context

