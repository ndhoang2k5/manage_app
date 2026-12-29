import React from 'react';
import { Alert } from 'antd';

// Ngày chưa đối chiếu không có số hoàn, nên phải nói rõ thay vì để người xem hiểu là 0.
const ReturnsCoverageAlert = ({ days }) => {
    if (!days?.total || days.done >= days.total) return null;
    return (
        <Alert
            type="warning"
            showIcon
            style={{ marginBottom: 8 }}
            message={days.done
                ? `Hoàn/trả mới đối chiếu được ${Math.floor((days.done / days.total) * 100)}% số ngày trong khoảng đang chọn. Số hoàn chưa đủ, Bán thực đang cao hơn thực tế.`
                : 'Khoảng thời gian này chưa đối chiếu hoàn/trả, nên chưa có số hoàn. Bán thực đang tạm bằng SL bán.'}
        />
    );
};

export const isReturnsMissing = (days) => Boolean(days?.total) && !days.done;

export default ReturnsCoverageAlert;
