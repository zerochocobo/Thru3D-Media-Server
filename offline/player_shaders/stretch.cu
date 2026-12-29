// CUDA adaptation of native/render-bridge/render_bridge.cpp (scale_fragment and stretch_frame_body).
__device__ float lerp_pixel(const unsigned char *image, int w, int h, int channels,
                            float x, float y, int c) {
    x = fminf(fmaxf(x, 0.f), w - 1.f);
    y = fminf(fmaxf(y, 0.f), h - 1.f);
    int x0 = (int)x, y0 = (int)y, x1 = min(x0 + 1, w - 1), y1 = min(y0 + 1, h - 1);
    float fx = x - x0, fy = y - y0;
    float a = image[(y0*w + x0)*channels + c] * (1-fx) + image[(y0*w + x1)*channels + c] * fx;
    float b = image[(y1*w + x0)*channels + c] * (1-fx) + image[(y1*w + x1)*channels + c] * fx;
    return a * (1-fy) + b * fy;
}
extern "C" __global__ void model_rgb(const unsigned char *rgb, int w, int h,
                                      unsigned char *small, int mw, int mh) {
    int x = blockIdx.x * blockDim.x + threadIdx.x, y = blockIdx.y * blockDim.y + threadIdx.y;
    if (x >= mw || y >= mh) return;
    int taps = fmaxf((float)w/mw, (float)h/mh) < 1.5f ? 1 : 4;
    for (int c = 0; c < 3; ++c) {
        float sum = 0;
        for (int j = 0; j < taps; ++j) for (int i = 0; i < taps; ++i)
            sum += lerp_pixel(rgb, w, h, 3, (x + (i+.5f)/taps)*w/mw-.5f,
                              (y + (j+.5f)/taps)*h/mh-.5f, c);
        small[(y*mw+x)*3+c] = (unsigned char)(sum/(taps*taps)+.5f);
    }
}
// The player's steady_pack / steady_box guided filter. Accumulate the
// quantized inputs as integers. Neighbourhoods at canvas edges are truncated.
extern "C" __global__ void steady_coeff(const unsigned char *guide, const unsigned char *depth,
                                        int w, int h, double2 *coeff) {
    int x = blockIdx.x * blockDim.x + threadIdx.x, y = blockIdx.y * blockDim.y + threadIdx.y;
    if (x >= w || y >= h) return;
    int g = 0, p = 0, gg = 0, gp = 0, count = 0;
    for (int j = max(0, y-3); j <= min(h-1, y+3); ++j)
        for (int i = max(0, x-3); i <= min(w-1, x+3); ++i) {
            int a = guide[j*w+i], b = depth[j*w+i];
            g += a; p += b; gg += a*a; gp += a*b; ++count;
        }
    // In byte space, scale the normalized regularizer by 255 squared.
    double slope = double(count*gp-g*p) / (count*gg-g*g + 2.5e-4*255*255*count*count);
    coeff[y*w+x] = make_double2(slope, (p-slope*g)/count);
}
extern "C" __global__ void steady_out(const unsigned char *guide, const double2 *coeff,
                                      int w, int h, unsigned char *out) {
    int x = blockIdx.x * blockDim.x + threadIdx.x, y = blockIdx.y * blockDim.y + threadIdx.y;
    if (x >= w || y >= h) return;
    double a = 0, b = 0;
    int count = 0;
    for (int j = max(0, y-3); j <= min(h-1, y+3); ++j)
        for (int i = max(0, x-3); i <= min(w-1, x+3); ++i) {
            double2 c = coeff[j*w+i];
            a += c.x; b += c.y; ++count;
        }
    int pixel = __double2int_rn((a*guide[y*w+x]+b)/count);
    out[y*w+x] = (unsigned char)max(0, min(255, pixel));
}
extern "C" __global__ void stretch_pair(const unsigned char *rgb, int w, int h,
                                        const unsigned char *near_map, int mw, int mh,
                                        float half_shift, unsigned char *pair) {
    int ox = blockIdx.x * blockDim.x + threadIdx.x, y = blockIdx.y * blockDim.y + threadIdx.y;
    if (ox >= 2*w || y >= h) return;
    float shown = ox % w, k = ox < w ? half_shift : -half_shift;
    float a = shown - .65f*k, b = shown + .35f*k;
    float lo = fminf(a,b), hi = fmaxf(a,b), sample_x = shown;
    float my = (y+.5f)*mh/h-.5f;
    for (int i = 0; i <= 6; ++i) {
        float p = .5f*(lo+hi);
        float n = lerp_pixel(near_map, mw, mh, 1, (p+.5f)*mw/w-.5f, my, 0)/255.f;
        sample_x = shown - (n-.35f)*k;
        if (p > sample_x) hi = p; else lo = p;
    }
    for (int c = 0; c < 3; ++c)
        pair[(y*(2*w)+ox)*3+c] = (unsigned char)(lerp_pixel(rgb,w,h,3,sample_x,y,c)+.5f);
}
