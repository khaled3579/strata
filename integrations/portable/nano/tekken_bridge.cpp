#include <cstring>
#include <memory>
#include "nc_tekken.hpp"
using strata::nemochonk::TekkenTokenizer;
// In-process bridge to the same Tekken v15 implementation used by the CLI.
static std::unique_ptr<TekkenTokenizer> tok;
extern "C" __declspec(dllexport) int initialize(const char *path) {
    try {
        std::string err;
        tok = std::make_unique<TekkenTokenizer>();
        if (!tok->load(path,err)) { std::fprintf(stderr,"%s\n",err.c_str()); return -1; }
        return tok->vocab_size;
    } catch (...) {return -1;}
}
extern "C" __declspec(dllexport) int encode(const char* text, int chat, int *ids, int cap) {
    try {
        auto out = chat ? tok->encode_chat_v15(text,"","low") : tok->encode_plain(text);
        if (out.size() > size_t(cap)) return -1;
        std::copy(out.begin(),out.end(),ids);
        return int(out.size());
    } catch (...) {return -1;}
}
extern "C" __declspec(dllexport) int decode(int id, char *dst, int cap) {
    try {
        auto piece=tok->decode_token(id,false);
        if (piece.size() > size_t(cap)) return -1;
        std::memcpy(dst,piece.data(),piece.size());
        return int(piece.size());
    } catch (...) {return -1;}
}
