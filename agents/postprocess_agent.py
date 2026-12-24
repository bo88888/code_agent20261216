from core.schema import ExecutionContext
from services.postprocess_service.processor import run_false_alarm_filter, run_qb_fusion

class PostprocessAgent:

    def run(self, context: ExecutionContext, progress=None) -> ExecutionContext:
        def emit(j, state, message):
            if progress is not None:
                progress(j, state, message)

        emit(0, "active", "开始虚警剔除阶段：检查检测标注的几何属性")
        region = context.parsed_requirement.get("target_region", {})
        # 1. 虚警剔除
        filtered_dets = run_false_alarm_filter(
            context.tool_results, region,
            log_callback=lambda msg: emit(0, "log", msg),
        )
        emit(0, "success", f"虚警剔除阶段完成，保留 {len(filtered_dets)} 个目标")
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
            "filtered_detection_count": len(filtered_dets),
            "fused_target_count": len(fused_targets),
            "spatial_fusion_executed": need_spatial_fusion,
        }
        emit(2, "success", f"结果汇总完成，共 {len(fused_targets)} 个目标")
        return context

