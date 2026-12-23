package dev.tokensafe.oumv;

import org.springframework.beans.BeansException;
import org.springframework.beans.factory.config.BeanPostProcessor;

import javax.sql.DataSource;

/**
 * Zero-boilerplate Spring {@link BeanPostProcessor} that wraps every {@link DataSource}
 * bean in {@link OumvDryRunDataSourceProxy} so {@code REQUIRES_NEW} and {@code @Async}
 * commit leaks are automatically caught during {@code X-TokenSafe-Dry-Run} requests.
 *
 * <p>Register with one bean declaration in a dev/test {@code @Configuration}:
 * <pre>{@code
 * @Bean
 * @Profile("!prod")
 * public static OumvDataSourceBeanPostProcessor oumvDataSourceProxyPostProcessor() {
 *     return new OumvDataSourceBeanPostProcessor();
 * }
 * }</pre>
 */
public class OumvDataSourceBeanPostProcessor implements BeanPostProcessor {

    @Override
    public Object postProcessAfterInitialization(Object bean, String beanName) throws BeansException {
        if (bean instanceof DataSource && !(bean instanceof OumvDryRunDataSourceProxy)) {
            return new OumvDryRunDataSourceProxy((DataSource) bean);
        }
        return bean;
    }
}
